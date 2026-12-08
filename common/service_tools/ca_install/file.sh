  certificate_file='./basaltwater-ca.crt'
  if [ ! -f "$certificate_file" ]; then
    printf 'Certificate file not found at %s. Set certificate_file to the path of your local copy.\n' \
      "$certificate_file" >&2
    exit 1
  fi
  cp -- "$certificate_file" "$temporary"
