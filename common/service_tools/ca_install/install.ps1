& {
  # Confirm this expected file hash independently over SSH or the host console.
  $ExpectedSha256 = '@FINGERPRINT@'
  $Temporary = [System.IO.Path]::GetTempFileName()
  try {
    # @DOWNLOAD@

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
