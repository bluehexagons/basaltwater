# Keep tokens in process memory. This file is also inlined in install.ps1.
if (-not (Get-Variable -Name GitHubApiCredentialResolved -Scope Script -ErrorAction SilentlyContinue)) {
    $script:GitHubApiCredentialResolved = $false
    $script:GitHubApiCredential = $null
    $script:GitHubApiMissingWarned = $false
    $script:GitHubApiRejectedWarned = $false
}

function Get-GitHubApiHeaders([uri]$Uri) {
    if (-not ($Uri.IsAbsoluteUri -and $Uri.Scheme -eq 'https' -and
        $Uri.DnsSafeHost -eq 'api.github.com' -and $Uri.Port -eq 443 -and -not $Uri.UserInfo)) {
        return @{}
    }
    if (-not $script:GitHubApiCredentialResolved) {
        $script:GitHubApiCredentialResolved = $true
        foreach ($name in @('GH_TOKEN', 'GITHUB_TOKEN')) {
            $token = ([string][Environment]::GetEnvironmentVariable($name)).Trim()
            if ($token -cmatch '\A[!-~]{1,4096}\z') {
                $script:GitHubApiCredential = @{ Token = $token; Source = $name }
                break
            }
        }
        if (-not $script:GitHubApiCredential) {
            $gh = Get-Command gh.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if (-not $gh -and $env:ProgramFiles) {
                $gh = Get-Item (Join-Path $env:ProgramFiles 'GitHub CLI\gh.exe') -ErrorAction SilentlyContinue
            }
            if ($gh) {
                $info = New-Object Diagnostics.ProcessStartInfo
                $info.FileName = if ($gh -is [IO.FileInfo]) { $gh.FullName } else { $gh.Source }
                $info.Arguments = 'auth token --hostname github.com'
                $info.UseShellExecute = $false
                $info.CreateNoWindow = $true
                $info.RedirectStandardOutput = $true
                $info.RedirectStandardError = $true
                $info.EnvironmentVariables.Remove('GH_DEBUG')
                $info.EnvironmentVariables.Remove('GH_TOKEN')
                $info.EnvironmentVariables.Remove('GITHUB_TOKEN')
                $process = New-Object Diagnostics.Process
                $process.StartInfo = $info
                try {
                    if ($process.Start()) {
                        $output = $process.StandardOutput.ReadToEndAsync()
                        $errors = $process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
                        if (-not $process.WaitForExit(5000)) { $process.Kill() }
                        elseif ($process.ExitCode -eq 0) {
                            $token = $output.GetAwaiter().GetResult().Trim()
                            if ($token -cmatch '\A[!-~]{1,4096}\z') {
                                $script:GitHubApiCredential = @{ Token = $token; Source = "the current user's gh login" }
                            }
                        }
                    }
                } catch {
                    # An unavailable CLI is treated like a missing login.
                } finally { $process.Dispose() }
            }
        }
    }
    if ($script:GitHubApiCredential) {
        return @{ Authorization = 'Bearer ' + $script:GitHubApiCredential.Token }
    }
    if (-not $script:GitHubApiMissingWarned) {
        $script:GitHubApiMissingWarned = $true
        Write-Warning 'No GitHub credential found in GH_TOKEN, GITHUB_TOKEN or the current user''s gh login. Set GH_TOKEN or sign in with gh auth login --hostname github.com. Trying GitHub anonymously.'
    }
    return @{}
}

function Invoke-BasaltwaterGitHubApi([uri]$Uri, [int]$TimeoutSec = 30) {
    $headers = Get-GitHubApiHeaders $Uri
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        try {
            return Invoke-RestMethod -UseBasicParsing -TimeoutSec $TimeoutSec -Uri $Uri -Headers $headers -MaximumRedirection 0 -ErrorAction Stop
        } catch {
            $status = 0
            if ($_.Exception.PSObject.Properties['Response'] -and $_.Exception.Response) {
                $status = [int]$_.Exception.Response.StatusCode
            }
            if ($status -ne 401 -or -not $headers.ContainsKey('Authorization')) {
                if ($status) { throw "GitHub API request failed (HTTP $status)." }
                throw 'GitHub API request failed.'
            }
            if (-not $script:GitHubApiRejectedWarned) {
                $script:GitHubApiRejectedWarned = $true
                $source = $script:GitHubApiCredential.Source
                Write-Warning "GitHub rejected the credential from $source. Replace the token or renew the gh login. Trying GitHub anonymously."
            }
            $headers = @{}
        }
    }
}
