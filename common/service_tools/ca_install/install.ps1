& {
  $DownloadUrls = @('@URLS@')
  # Confirm this expected file hash independently over SSH or the host console.
  $ExpectedSha256 = '@FINGERPRINT@'
  $Temporary = [System.IO.Path]::GetTempFileName()
  try {
    if ($DownloadUrls.Count -eq 0) {
      Copy-Item -LiteralPath .\basaltwater-ca.crt -Destination $Temporary -ErrorAction Stop
    } else {
      $Downloaded = $false
      foreach ($DownloadUrl in $DownloadUrls) {
        Write-Host "Downloading public CA from $DownloadUrl"
        Clear-Content -LiteralPath $Temporary -ErrorAction Stop
        try {
          Invoke-WebRequest -Uri $DownloadUrl -OutFile $Temporary -UseBasicParsing `
            -MaximumRedirection 0 -TimeoutSec 60 -ErrorAction Stop
          $Downloaded = $true
          break
        } catch {
          Write-Warning $_.Exception.Message
        }
      }
      if (-not $Downloaded) {
        throw 'Could not download the public CA. Transfer it over SSH and choose Local certificate file.'
      }
    }

    $ActualSha256 = (Get-FileHash -LiteralPath $Temporary -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
    if ($ActualSha256 -ne $ExpectedSha256) {
      throw 'SHA-256 mismatch. Certificate was not installed.'
    }
    & certutil.exe -user -addstore -f Root $Temporary
    if ($LASTEXITCODE -ne 0) {
      throw "certutil failed with exit code $LASTEXITCODE"
    }
    Write-Host 'Certificate verified and installed. Fully restart your browser.'
  } finally {
    Remove-Item -LiteralPath $Temporary -Force -ErrorAction SilentlyContinue
  }
}
