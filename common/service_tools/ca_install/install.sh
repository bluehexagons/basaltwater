(
  set -eu
  # Confirm this expected file hash independently over SSH or the host console.
  expected_sha256='@FINGERPRINT@'
  temporary=$(mktemp)
  trap 'rm -f "$temporary"' EXIT

  # @DOWNLOAD@

  actual_sha256=$(@CHECKSUM@ "$temporary")
  actual_sha256=${actual_sha256%% *}
  if [ "$actual_sha256" != "$expected_sha256" ]; then
    echo 'SHA-256 mismatch. Certificate was not installed.' >&2
    exit 1
  fi

  certificate="$temporary"
  # @INSTALL@
  echo 'Certificate verified and installed. Fully restart your browser.'
)
