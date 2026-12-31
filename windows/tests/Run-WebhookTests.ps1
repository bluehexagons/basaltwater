<# Native relay tests use ephemeral loopback HTTPS receivers and disposable certificate keys. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
. (Join-Path $PSScriptRoot '..\Webhook.Common.ps1')

function New-WebhookFixtureCertificate([string]$Address, $SharedKey = $null) {
    $key = if ($SharedKey) { $SharedKey } else { [Security.Cryptography.RSA]::Create(2048) }
    try {
        $request = [Security.Cryptography.X509Certificates.CertificateRequest]::new(
            "CN=$Address", $key, [Security.Cryptography.HashAlgorithmName]::SHA256,
            [Security.Cryptography.RSASignaturePadding]::Pkcs1)
        $names = [Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
        $names.AddIpAddress([Net.IPAddress]::Parse($Address))
        $request.CertificateExtensions.Add($names.Build())
        $issued = $request.CreateSelfSigned([DateTimeOffset]::UtcNow.AddHours(-1), [DateTimeOffset]::UtcNow.AddHours(1))
        try {
            # Schannel needs an imported key handle for server authentication.
            return [Security.Cryptography.X509Certificates.X509Certificate2]::new(
                $issued.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx))
        } finally { $issued.Dispose() }
    } finally { if (-not $SharedKey) { $key.Dispose() } }
}

function Test-WebhookFixture([bool]$NameMatches, [int[]]$ResponseCodes, [switch]$Changed) {
    $trust = [IO.Directory]::CreateTempSubdirectory()
    function Get-NativeWebhookTrustDirectory { return $trust.FullName }
    $rejected = -not $NameMatches -or $Changed
    $ip = if ($NameMatches) { '127.0.0.1' } else { '127.0.0.2' }
    $keyPair = [Security.Cryptography.RSA]::Create(2048)
    $renewed = $null
    try {
        $certificate = New-WebhookFixtureCertificate $ip $keyPair
        if ($ResponseCodes.Count -eq 2) {
            $renewed = New-WebhookFixtureCertificate $ip $keyPair
            Assert-True ($renewed.Thumbprint -ne $certificate.Thumbprint) 'The renewed fixture must have a different leaf'
        }
    } finally { $keyPair.Dispose() }
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $job = $null
    try {
        $job = Start-ThreadJob -ArgumentList $listener, $certificate, $ResponseCodes, $rejected, $renewed -ScriptBlock {
            param($Listener, $Certificate, $ResponseCodes, $Rejected, $Renewed)
            foreach ($status in $ResponseCodes) {
                $client = $Listener.AcceptTcpClient()
                $client.ReceiveTimeout = 12000
                $stream = [Net.Security.SslStream]::new($client.GetStream())
                try {
                    try { $stream.AuthenticateAsServer($Certificate) }
                    catch { return }
                    $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::UTF8, $false, 1024, $true)
                    try {
                        $headers = @{}
                        # With TLS 1.3 a client's rejection can arrive after the server's handshake.
                        try { $requestLine = $reader.ReadLine() }
                        catch { if ($Rejected) { return }; throw }
                        if (-not $requestLine) { return }
                        while ($line = $reader.ReadLine()) {
                            $name, $value = $line.Split(':', 2)
                            $headers[$name] = $value.Trim()
                        }
                        $body = [char[]]::new([int]$headers['Content-Length'])
                        $count = $reader.ReadBlock($body, 0, $body.Length)
                        $crlf = [string][char]13 + [char]10
                        $response = "HTTP/1.1 $status Fixture" + $crlf + "Location: /redirected" + $crlf + "Content-Length: 0" + $crlf * 2
                        $bytes = [Text.Encoding]::ASCII.GetBytes($response)
                        $stream.Write($bytes, 0, $bytes.Length)
                        [pscustomobject]@{ Request = $requestLine; Headers = $headers; Payload = (-join $body[0..($count-1)] | ConvertFrom-Json) }
                    } finally { $reader.Dispose() }
                } finally { $stream.Dispose(); $client.Dispose() }
                if ($Renewed) { $Certificate = $Renewed }
            }
        }
        $token = 'fixture_token_' + ('x' * 32)
        $link = "https://127.0.0.1:$($listener.LocalEndpoint.Port)/api/v1/notifications#$token"
        if ($Changed -or $renewed) {
            $origin = "127.0.0.1/$($listener.LocalEndpoint.Port)"
            $key = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($origin)))
            # Emulate a previous installation that only saved the leaf.
            $original = $certificate.GetCertHash([Security.Cryptography.HashAlgorithmName]::SHA256)
            if ($Changed) { $original = [byte[]]::new(32) }
            [IO.File]::WriteAllBytes((Join-Path $trust.FullName "$key.sha256"), $original)
        }
        $protected = Protect-NativeWebhook $link
        if ($ResponseCodes.Count -eq 2) {
            $first = "https://127.0.0.1:$($listener.LocalEndpoint.Port)/webhook?groups=one,two"
            $protected = (Protect-NativeWebhook $first) + ',' + $protected
        }
        Assert-True ($protected -notmatch 'fixture_token|127\.0\.0\.1') 'Webhook link was not encrypted'
        $state = [pscustomobject]@{ ProtectedWebhook = $protected; Revision = 'a' * 40 }
        $report = Send-NativeSetupWebhook $state failed 6>&1 | Out-String
        Assert-True ($report -notmatch 'fixture_token|127\.0\.0\.1') 'Webhook result exposed the receiver or bearer token'
        $receipt = $state.WebhookDelivery
        Assert-True ($receipt.State -eq 'attempted' -and $receipt.SetupOutcome -eq 'failed' -and
            $receipt.Results.Count -eq $ResponseCodes.Count -and
            ($receipt | ConvertTo-Json -Depth 5) -notmatch 'fixture_token|127\.0\.0\.1|ProtectedWebhook') 'Delivery receipt lost outcomes or retained webhook credentials'
        Assert-True ([bool](Wait-Job -Job $job -Timeout 14)) 'Loopback receiver did not settle'
        $delivery = Receive-Job -Job $job
        if ($ResponseCodes.Count -eq 2) {
            Assert-True ($delivery.Count -eq 2 -and $report -match 'webhook 1 of 2.*HTTP 503' -and
                $report -match 'webhook 2 of 2 delivered') 'A failed destination prevented the next delivery'
            Assert-True ($receipt.Results[0].State -eq 'rejected' -and $receipt.Results[0].HttpStatus -eq 503 -and
                $receipt.Results[1].State -eq 'delivered' -and $receipt.Results[1].HttpStatus -eq 204) 'Delivery receipt lost destination order or HTTP outcomes'
            Assert-True ($delivery[0].Request -ceq 'POST /webhook?groups=one,two HTTP/1.1' -and
                -not $delivery[0].Headers.ContainsKey('Authorization') -and
                $delivery[0].Payload.event.id -eq $delivery[1].Payload.event.id) 'Deliveries lost URL data, isolated credentials or event identity'
            $delivery = $delivery[1]
        }
        if ($rejected) {
            Assert-True (-not $delivery -and $report -match 'could not be delivered') 'A mismatched self-signed certificate was accepted'
            Assert-True ($receipt.Results[0].State -eq 'failed' -and $null -eq $receipt.Results[0].HttpStatus) 'TLS failure was not retained as a failed attempt'
            Assert-True ($receipt.Results[0].Reason -ceq 'certificate' -and $report -match 'reason: certificate') 'TLS failure lost its cause'
        } else {
            $expected = if ($ResponseCodes[-1] -eq 204) { 'Setup webhook.*delivered' } else { "HTTP $($ResponseCodes[-1])" }
            Assert-True ($report -match $expected -and $delivery) "Webhook result did not report the HTTP outcome: $report"
            Assert-True ($delivery.Request -eq 'POST /api/v1/notifications HTTP/1.1' -and
                $delivery.Headers.Authorization -ceq "Bearer $token") 'Panel bearer fragment or authorization was mishandled'
            Assert-True ($delivery.Payload.schema_version -eq 2 -and $delivery.Payload.event.type -eq 'setup' -and
                $delivery.Payload.event.status -eq 'error' -and $delivery.Payload.data.phase -eq 'failed' -and
                $delivery.Payload.event.id -eq $delivery.Headers['X-Basaltwater-Event-ID']) 'Windows event did not follow the panel contract'
        }
    } finally {
        $listener.Stop()
        if ($job) { Remove-Job -Job $job -Force }
        $certificate.Dispose()
        if ($renewed) { $renewed.Dispose() }
        $trust.Delete($true)
    }
}

Test-WebhookFixture $true 204 -Changed
Test-WebhookFixture $true 204
Test-WebhookFixture $true 302
Test-WebhookFixture $false 204
Test-WebhookFixture $true 503,204
# Private LAN panels: a loopback panel and its CA download stand in for the real one.
function New-PanelFixtureCertificate([string]$Name, $Issuer, [int]$ExpiresInMinutes = 60, [string]$Address = '127.0.0.3') {
    $key = [Security.Cryptography.RSA]::Create(2048)
    try {
        $request = [Security.Cryptography.X509Certificates.CertificateRequest]::new(
            "CN=$Name", $key, [Security.Cryptography.HashAlgorithmName]::SHA256, [Security.Cryptography.RSASignaturePadding]::Pkcs1)
        $start = [DateTimeOffset]::UtcNow.AddMinutes(-30); $end = [DateTimeOffset]::UtcNow.AddMinutes($ExpiresInMinutes)
        if (-not $Issuer) {
            $request.CertificateExtensions.Add([Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($true, $false, 0, $true))
            return $request.CreateSelfSigned($start.AddMinutes(-30), $end.AddMinutes(60))
        }
        $names = [Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
        $names.AddIpAddress([Net.IPAddress]::Parse($Address))
        $request.CertificateExtensions.Add($names.Build())
        $issued = $request.Create($Issuer, $start, $end, [guid]::NewGuid().ToByteArray())
        try {
            $paired = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::CopyWithPrivateKey($issued, $key)
            try {
                return [Security.Cryptography.X509Certificates.X509Certificate2]::new(
                    $paired.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx))
            } finally { $paired.Dispose() }
        } finally { $issued.Dispose() }
    } finally { $key.Dispose() }
}

function Test-PanelFixture($Certificate, $PanelCa, [string]$Pin, [string]$Reason, [switch]$Enrolls, [int]$Downloads = 0, [string]$Case, [switch]$CheckQuiet) {
    # Loopback is outside the real LAN ranges, which are checked separately below.
    function Test-NativeLanPanel($Target) { return [bool]$Target.Token -and -not $Target.CaHash }
    $trust = [IO.Directory]::CreateTempSubdirectory()
    function Get-NativeWebhookTrustDirectory { return $trust.FullName }
    $address = [Net.IPAddress]::Parse('127.0.0.3')
    $panel = [Net.Sockets.TcpListener]::new($address, 0); $panel.Start()
    $download = $null; $jobs = @()
    $received = [Collections.Concurrent.ConcurrentQueue[string]]::new()
    $downloaded = [Collections.Concurrent.ConcurrentQueue[string]]::new()
    try {
        $jobs += Start-ThreadJob -ArgumentList $panel, $Certificate, $received -ScriptBlock {
            param($Listener, $Certificate, $Received)
            while ($true) {
                try { $client = $Listener.AcceptTcpClient() } catch { return }
                $client.ReceiveTimeout = 5000
                $stream = [Net.Security.SslStream]::new($client.GetStream())
                try {
                    $stream.AuthenticateAsServer($Certificate)
                    $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::UTF8, $false, 1024, $true)
                    $lines = @(while ($line = $reader.ReadLine()) { $line })
                    if ($lines.Count) {
                        $Received.Enqueue($lines -join '|')
                        $bytes = [Text.Encoding]::ASCII.GetBytes("HTTP/1.1 204 Fixture`r`nConnection: close`r`n`r`n")
                        $stream.Write($bytes, 0, $bytes.Length)
                    }
                } catch { $null = $_ } # A rejected or inspection-only handshake sends no request.
                finally { $stream.Dispose(); $client.Dispose() }
            }
        }
        $hash = ''
        if ($PanelCa) {
            $pem = [Text.Encoding]::ASCII.GetBytes($PanelCa.ExportCertificatePem() + "`n")
            $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($pem)).ToLowerInvariant()
            $download = [Net.Sockets.TcpListener]::new($address, 8442); $download.Start()
            $jobs += Start-ThreadJob -ArgumentList $download, $pem, $downloaded -ScriptBlock {
                param($Listener, $Pem, $Downloaded)
                while ($true) {
                    try { $client = $Listener.AcceptTcpClient() } catch { return }
                    try {
                        $reader = [IO.StreamReader]::new($client.GetStream(), [Text.Encoding]::ASCII, $false, 1024, $true)
                        $lines = @(while ($line = $reader.ReadLine()) { $line })
                        $Downloaded.Enqueue($lines -join '|')
                        $head = [Text.Encoding]::ASCII.GetBytes("HTTP/1.1 200 Fixture`r`nContent-Length: $($Pem.Length)`r`nConnection: close`r`n`r`n")
                        $client.GetStream().Write($head, 0, $head.Length); $client.GetStream().Write($Pem, 0, $Pem.Length)
                    } finally { $client.Dispose() }
                }
            }
        }
        $token = 'fixture_token_' + ('y' * 32)
        if ($CheckQuiet) {
            $quiet = [pscustomobject]@{
                ProtectedWebhook = Protect-NativeWebhook "https://127.0.0.3:$($panel.LocalEndpoint.Port)/hook"
                NotificationLevel = 'warning'
            }
            $null = Send-NativeSetupWebhook $quiet complete
            Assert-True ($quiet.WebhookDelivery.State -eq 'skipped' -and $quiet.WebhookDelivery.Results.Count -eq 0 -and
                $received.Count -eq 0 -and $trust.GetFiles('*.spki').Count -eq 1) 'Quiet setup must learn the key without sending an event'
        }
        $link = "https://127.0.0.3:$($panel.LocalEndpoint.Port)/api/v1/notifications#$token"
        if ($Pin -eq 'panel') { $link += ".ca-sha256=$hash" }
        # The first link is unreadable, so enrollment must update only its own entry.
        $saved = 'ab,' + (Protect-NativeWebhook $link)
        $state = [pscustomobject]@{ ProtectedWebhook = $saved; Revision = 'a' * 40 }
        $report = Send-NativeSetupWebhook $state complete 6>&1 | Out-String
        $result = $state.WebhookDelivery.Results[1]
        Assert-True ("$report $($state.WebhookDelivery | ConvertTo-Json -Depth 5)" -notmatch 'fixture_token|127\.0\.0\.3|[0-9a-f]{64}') "${Case}: output exposed the panel, token or pin"
        Assert-True ($downloaded.Count -eq $Downloads) "${Case}: expected $Downloads CA downloads, got $($downloaded.Count)"
        Assert-True (($downloaded -join ' ') -notmatch 'fixture_token|Authorization') "${Case}: CA download carried credentials"
        if ($Reason) {
            Assert-True ($result.State -eq 'failed' -and $result.Reason -ceq $Reason) "${Case}: expected $Reason, got $($result.State) $($result | ConvertTo-Json -Compress)"
            Assert-True ($received.Count -eq 0) "${Case}: an untrusted panel received the event"
        } else {
            Assert-True ($result.State -eq 'delivered' -and $received.Count -eq 1 -and "$received" -match "Authorization: Bearer $token(\||$)") "${Case}: panel did not receive one authorized event: $($result | ConvertTo-Json -Compress)"
        }
        if (-not $Enrolls) {
            Assert-True ($state.ProtectedWebhook -ceq $saved -and $report -notmatch 'private CA') "${Case}: saved link changed"
            return
        }
        $links = $state.ProtectedWebhook.Split(',')
        $target = Read-NativeWebhookTarget $links[1]
        Assert-True ($links.Count -eq 2 -and $links[0] -ceq 'ab' -and $target.CaHash -ceq $hash -and $target.Token -ceq $token -and
            $report -match 'webhook 2 of 2: saved the panel') "${Case}: panel CA was not pinned to its own link"
        # Later deliveries go straight to the pinned CA.
        $pinned = $state.ProtectedWebhook
        $report = Send-NativeSetupWebhook $state complete 6>&1 | Out-String
        Assert-True ($state.WebhookDelivery.Results[1].State -eq 'delivered' -and $received.Count -eq 2 -and
            $state.ProtectedWebhook -ceq $pinned -and $report -notmatch 'private CA') "${Case}: pinned link was not reused"
    } finally {
        $panel.Stop(); if ($download) { $download.Stop() }
        $jobs | Remove-Job -Force
        $trust.Delete($true)
    }
}

$panelCa = New-PanelFixtureCertificate 'Fixture panel CA'
$otherCa = New-PanelFixtureCertificate 'Other fixture CA'
$issued = New-PanelFixtureCertificate 'panel' $panelCa
$expired = New-PanelFixtureCertificate 'panel' $panelCa -ExpiresInMinutes -5
$misnamed = New-PanelFixtureCertificate 'panel' $panelCa -Address '127.0.0.4'
$selfSigned = New-WebhookFixtureCertificate '127.0.0.3'
try {
    # Enrollment reads the CA, then delivery reads it again to check the new pin.
    Test-PanelFixture $issued $panelCa -Enrolls -Downloads 2 -Case 'Private CA'
    Test-PanelFixture $issued $null -Reason panel-ca -Case 'CA download unavailable'
    Test-PanelFixture $issued $otherCa -Reason panel-ca -Downloads 1 -Case 'Unrelated CA'
    Test-PanelFixture $expired $panelCa -Reason certificate -Case 'Expired certificate'
    Test-PanelFixture $misnamed $panelCa -Reason certificate -Case 'Wrong address'
    Test-PanelFixture $selfSigned $null -Case 'Self-signed receiver'
    Test-PanelFixture $selfSigned $null -CheckQuiet -Case 'Quiet setup'
    Test-PanelFixture $selfSigned $panelCa -Pin panel -Reason certificate -Downloads 1 -Case 'Pinned link'
} finally { foreach ($certificate in @($panelCa, $otherCa, $issued, $expired, $misnamed, $selfSigned)) { $certificate.Dispose() } }

$token = 'z' * 32
foreach ($case in @(
    @('https://10.1.2.3:8443/api/v1/notifications', $true), @('https://172.16.0.1/api/v1/notifications', $true),
    @('https://172.31.255.1/api/v1/notifications', $true), @('https://192.168.1.2/api/v1/notifications', $true),
    @('https://[fd12:3456::1]:8443/api/v1/notifications', $true),
    @('https://172.15.0.1/api/v1/notifications', $false), @('https://172.32.0.1/api/v1/notifications', $false),
    @('https://192.0.2.1/api/v1/notifications', $false), @('https://127.0.0.1/api/v1/notifications', $false),
    @('https://169.254.1.1/api/v1/notifications', $false), @('https://[2001:db8::1]/api/v1/notifications', $false),
    @('https://[fe80::1]/api/v1/notifications', $false), @('https://[::ffff:10.0.0.1]/api/v1/notifications', $false),
    @('https://panel.example.invalid/api/v1/notifications', $false),
    @('https://10.1.2.3/webhook', $false), @('https://10.1.2.3/api/v1/notifications?a=b', $false)
)) {
    $target = ConvertTo-NativeWebhookTarget "$($case[0])#$token"
    Assert-True ((Test-NativeLanPanel $target) -eq $case[1]) "Wrong LAN panel decision for $($case[0])"
}
$link = 'https://10.1.2.3/api/v1/notifications'
Assert-True (-not (Test-NativeLanPanel (ConvertTo-NativeWebhookTarget $link))) 'A link without a token was treated as a panel'
Assert-True (-not (Test-NativeLanPanel (ConvertTo-NativeWebhookTarget "$link#$token.ca-sha256=$('a' * 64)"))) 'A pinned link was enrolled again'

foreach ($level in @('off','warning','error')) {
    $state = [pscustomobject]@{ ProtectedWebhook = 'invalid'; NotificationLevel = $level }
    Assert-True (-not (Send-NativeSetupWebhook $state complete 6>&1)) "Notification level $level leaked a success event"
    Assert-True ($state.WebhookDelivery.State -eq 'skipped' -and $state.WebhookDelivery.Results.Count -eq 0) 'Suppressed delivery was recorded as attempted'
}
# A refused connection and an unreadable saved link are different repairs.
$closed = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$closed.Start(); $port = $closed.LocalEndpoint.Port; $closed.Stop()
$state = [pscustomobject]@{ ProtectedWebhook = (Protect-NativeWebhook "https://127.0.0.1:$port/private-path") + ',ab'; Revision = 'a' * 40 }
$report = Send-NativeSetupWebhook $state failed 6>&1 | Out-String
Assert-True (($state.WebhookDelivery.Results.Reason -join ',') -ceq 'connection,saved-link' -and
    ($state.WebhookDelivery.Results.State -join ',') -ceq 'failed,failed') "Delivery causes were wrong: $($state.WebhookDelivery.Results.Reason)"
Assert-True ($report -match 'reason: connection' -and $report -match 'reason: saved-link' -and
    "$report $($state.WebhookDelivery | ConvertTo-Json -Depth 5)" -notmatch 'private-path|127\.0\.0\.1') 'Delivery cause exposed the receiver'
foreach ($case in @(
    @([Net.Sockets.SocketException]::new(11001), 'name-resolution'), @([Net.Sockets.SocketException]::new(10060), 'timeout'),
    @([Threading.Tasks.TaskCanceledException]::new(), 'timeout'), @([IO.IOException]::new('private receiver'), 'other'),
    @([Basaltwater.PanelCaException]::new([Net.Sockets.SocketException]::new(10061)), 'panel-ca')
)) {
    $wrapped = [Net.Http.HttpRequestException]::new('private receiver', $case[0])
    Assert-True ([Basaltwater.WindowsWebhook]::FailureReason($wrapped) -ceq $case[1]) "Failure was not reported as $($case[1])"
}
$pin = 'a' * 64
$panel = ConvertTo-NativeWebhookTarget ("https://panel.example.invalid/api/v1/notifications#" + ('b' * 32) + ".ca-sha256=$pin")
Assert-True ($panel.CaHash -ceq $pin -and $panel.Token -ceq ('b' * 32)) 'CA-pinned panel link was not parsed'
Write-Host 'Native setup webhook tests passed.'
