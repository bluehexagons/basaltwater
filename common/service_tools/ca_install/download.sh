  download_ca() {
    if command -v curl >/dev/null 2>&1; then
      curl --fail --location --max-redirs 0 --proto '=@PROTOCOL@' --show-error \
        --connect-timeout 10 --max-time 60 --max-filesize 1048576 --output "$temporary" "$1"
    elif command -v wget >/dev/null 2>&1; then
      wget @WGET_HTTPS@--max-redirect=0 --timeout=60 --tries=1 --output-document="$temporary" "$1"
    else
      echo 'Install curl or wget, then run this script again.' >&2
      exit 1
    fi
  }

  downloaded=false
  for download_url in @URLS@; do
    printf 'Downloading public CA from %s\n' "$download_url"
    : > "$temporary"
    if download_ca "$download_url"; then
      downloaded=true
      break
    fi
  done
  if [ "$downloaded" = false ]; then
    echo 'Could not download the public CA. Transfer it over SSH and choose Local certificate file.' >&2
    exit 1
  fi
