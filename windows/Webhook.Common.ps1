<# Native setup-result webhooks. Saved URLs use current-user Windows DPAPI. #>
function Protect-NativeWebhook([string]$Value) {
    $secret = if ($Value -eq '-') { Read-Host 'Webhook URL or panel sender link' -AsSecureString }
        else { ConvertTo-SecureString $Value -AsPlainText -Force }
    if (-not $secret) { throw 'No webhook URL was entered. Run the PowerShell installer in an interactive terminal.' }
    try {
        if (-not $secret.Length -or $secret.Length -gt 4096) { throw 'Enter a webhook URL of at most 4096 characters.' }
        $protected = ConvertFrom-SecureString $secret -ErrorAction Stop
        $null = Read-NativeWebhookTarget $protected
        return $protected
    } finally { $secret.Dispose() }
}

function Unprotect-NativeWebhook([string]$Protected) {
    if ($Protected -notmatch '\A[0-9a-f]{2,20000}\z') { throw 'Invalid protected webhook link.' }
    try {
        $secret = ConvertTo-SecureString $Protected -ErrorAction Stop
    } catch { throw 'The webhook link could not be decrypted for this Windows account.' }
    $pointer = [IntPtr]::Zero
    try {
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    } finally {
        if ($pointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
        $secret.Dispose()
    }
}

function Read-NativeWebhookTarget([string]$Protected) {
    return ConvertTo-NativeWebhookTarget (Unprotect-NativeWebhook $Protected)
}

function Read-NativeWebhookTargets([string]$Protected) {
    foreach ($link in $Protected.Split(',')) { Read-NativeWebhookTarget $link }
}

function ConvertTo-NativeWebhookTarget([string]$Value) {
    $uri = $null
    if ($Value.Length -gt 4096 -or $Value -notmatch '\Ahttps?://' -or $Value -match '[\x00-\x20\x7f\\]' -or
        -not [uri]::TryCreate($Value, [UriKind]::Absolute, [ref]$uri) -or
        -not $uri.Host -or $Value -match '\Ahttps?://[^/?#]*@' -or $uri.Port -lt 1) {
        throw 'Enter an HTTP or HTTPS webhook URL without user information.'
    }
    $token = ''; $digest = ''
    if ($uri.Fragment) {
        if ($uri.Scheme -ne 'https' -or
            $uri.Fragment -cnotmatch '\A#([A-Za-z0-9_-]{32,256})(?:\.ca-sha256=([a-f0-9]{64}))?\z') {
            throw 'Use an HTTPS bearer link with a valid token and optional CA hash.'
        }
        $token = $Matches[1]
        if ($Matches.ContainsKey(2)) { $digest = $Matches[2] }
    }
    return @{ Url = $uri.GetLeftPart([UriPartial]::Query); Token = $token; CaHash = $digest }
}

function Test-NativeLanPanel($Target) {
    # A token-only Basaltwater panel link to a private address, as on Linux
    # senders. First contact relies on the LAN; later deliveries use the pin.
    $uri = [uri]$Target.Url; $address = $null
    if (-not $Target.Token -or $Target.CaHash -or $uri.Scheme -ne 'https' -or $uri.Query -or
        $uri.AbsolutePath -cne '/api/v1/notifications' -or
        $uri.HostNameType -notin @([UriHostNameType]::IPv4, [UriHostNameType]::IPv6) -or
        -not [Net.IPAddress]::TryParse($uri.DnsSafeHost, [ref]$address)) { return $false }
    $bytes = $address.GetAddressBytes()
    if ($bytes.Count -eq 16) { return ($bytes[0] -band 0xfe) -eq 0xfc -and -not $address.ScopeId }
    return $bytes[0] -eq 10 -or ($bytes[0] -eq 172 -and ($bytes[1] -band 0xf0) -eq 16) -or
        ($bytes[0] -eq 192 -and $bytes[1] -eq 168)
}

function Get-NativeWebhookTrustDirectory {
    return Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Basaltwater/notification-trust'
}

function Send-NativeSetupWebhook($State, [ValidateSet('complete','failed','restart-required')][string]$Outcome) {
    if (-not $State.PSObject.Properties['ProtectedWebhook'] -or -not $State.ProtectedWebhook) { return }
    $level = if ($State.PSObject.Properties['NotificationLevel']) { $State.NotificationLevel } else { 'normal' }
    $receipt = [pscustomobject]@{ State = 'skipped'; SetupOutcome = $Outcome; CompletedUtc = [DateTimeOffset]::UtcNow.ToString('o')
        Results = @() }
    $State | Add-Member NoteProperty WebhookDelivery $receipt -Force
    if ($level -eq 'off') { return }
    $verifyOnly = ($level -in @('warning','error') -and $Outcome -eq 'complete') -or
        ($level -eq 'error' -and $Outcome -eq 'restart-required')
    try {
        if (-not ('Basaltwater.WindowsWebhook' -as [type])) {
            Add-Type -Path (Join-Path $PSScriptRoot 'WindowsWebhook.cs') -ErrorAction Stop 2>$null
        }
        $trustDirectory = Get-NativeWebhookTrustDirectory
        if (-not $verifyOnly) {
            $id = [guid]::NewGuid().ToString('N')
            $status, $message = switch ($Outcome) {
                'complete' { 'good'; 'Native Windows setup completed.' }
                'failed' { 'error'; 'Native Windows setup failed. Check the setup output on the workstation.' }
                'restart-required' { 'warning'; 'Native Windows setup needs a restart to continue.' }
            }
            $payload = @{
                schema_version = 2
                event = @{ id = $id; occurred_at = [DateTimeOffset]::UtcNow.ToString('o'); type = 'setup';
                    state = $(if ($Outcome -eq 'complete') { 'success' } else { 'firing' })
                    status = $status; deduplication_key = $null }
                operator = @{ subject = 'Basaltwater Windows setup'; job = 'setup'; system = [Environment]::MachineName;
                    what_happened = $message; suggested_actions = @(); details = '' }
                data = @{ platform = 'windows'; profile = 'agent_windows'; revision = $State.Revision; phase = $Outcome }
            } | ConvertTo-Json -Depth 5 -Compress
        }
    } catch {
        $receipt.State = 'unavailable'
        Write-Host '  [WARNING] Setup webhook delivery is unavailable.'
        return
    }
    $index = 0
    $links = $State.ProtectedWebhook.Split(',')
    $receipt.Results = @(foreach ($link in $links) {
        $index++
        $label = if ($links.Count -eq 1) { 'Setup webhook' } else { "Setup webhook $index of $($links.Count)" }
        $reason = 'saved-link'
        try {
            $target = Read-NativeWebhookTarget $link
            $reason = 'other'
            if (Test-NativeLanPanel $target) {
                $hash = [Basaltwater.WindowsWebhook]::EnrollPanelCa($target.Url, $trustDirectory)
                if ($hash) {
                    # The caller saves State, so later runs require this CA.
                    $target.CaHash = $hash
                    $links[$index - 1] = Protect-NativeWebhook ((Unprotect-NativeWebhook $link) + '.ca-sha256=' + $hash)
                    $State.ProtectedWebhook = $links -join ','
                    Write-Host "  ${label}: saved the panel's private CA for later deliveries."
                }
            }
            if ($verifyOnly) {
                # No event, HTTP request to the webhook, or bearer token.
                [Basaltwater.WindowsWebhook]::CheckTrust($target.Url, $target.CaHash, $trustDirectory)
                continue
            }
            $response = [Basaltwater.WindowsWebhook]::Send($target.Url, $target.Token, $target.CaHash, $id, $payload, $trustDirectory)
            if ($response -ge 200 -and $response -lt 300) {
                Write-Host "  $label delivered."
                [pscustomobject]@{ State = 'delivered'; HttpStatus = $response }
            } else {
                Write-Host "  [WARNING] $label was rejected (HTTP $response)."
                [pscustomobject]@{ State = 'rejected'; HttpStatus = $response }
            }
        } catch {
            if ($reason -ne 'saved-link') { $reason = [Basaltwater.WindowsWebhook]::FailureReason($_.Exception) }
            if ($verifyOnly) {
                if ($reason -ne 'saved-link') { Write-Host "  [WARNING] $label TLS check failed (reason: $reason)." }
                continue
            }
            Write-Host "  [WARNING] $label could not be delivered (reason: $reason). Check the saved link, network and certificate."
            [pscustomobject]@{ State = 'failed'; HttpStatus = $null; Reason = $reason }
        }
    })
    if (-not $verifyOnly) { $receipt.State = 'attempted' }
    $receipt.CompletedUtc = [DateTimeOffset]::UtcNow.ToString('o')
}
