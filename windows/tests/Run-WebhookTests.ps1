<# Native relay tests use ephemeral loopback HTTPS receivers and disposable certificate keys. #>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-True([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
. (Join-Path $PSScriptRoot '..\Webhook.Common.ps1')

function New-WebhookFixtureCertificate([string]$Address) {
    $key = [Security.Cryptography.RSA]::Create(2048)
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
    } finally { $key.Dispose() }
}

function Test-WebhookFixture([bool]$NameMatches, [int[]]$ResponseCodes) {
    $ip = if ($NameMatches) { '127.0.0.1' } else { '127.0.0.2' }
    $certificate = New-WebhookFixtureCertificate $ip
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $job = $null
    try {
        $job = Start-ThreadJob -ArgumentList $listener, $certificate, $ResponseCodes, $NameMatches -ScriptBlock {
            param($Listener, $Certificate, $ResponseCodes, $NameMatches)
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
                        try { $requestLine = $reader.ReadLine() }
                        catch { if (-not $NameMatches) { return }; throw }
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
            }
        }
        $token = 'fixture_token_' + ('x' * 32)
        $link = "https://127.0.0.1:$($listener.LocalEndpoint.Port)/api/v1/notifications#$token"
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
        if (-not $NameMatches) {
            Assert-True (-not $delivery -and $report -match 'could not be delivered') 'A self-signed certificate with the wrong hostname was accepted'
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
    }
}

Test-WebhookFixture $true 204
Test-WebhookFixture $true 302
Test-WebhookFixture $false 204
Test-WebhookFixture $true 503,204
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
