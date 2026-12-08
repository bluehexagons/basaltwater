    $DownloadUrls = @('@URLS@')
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
