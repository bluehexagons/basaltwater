    $CertificateFile = '.\basaltwater-ca.crt'
    if (-not (Test-Path -LiteralPath $CertificateFile -PathType Leaf)) {
      throw "Certificate file not found at $CertificateFile. Set the CertificateFile variable to the path of your local copy."
    }
    Copy-Item -LiteralPath $CertificateFile -Destination $Temporary -ErrorAction Stop
