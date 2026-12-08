  if [ "$(id -u)" = 0 ]; then
    echo 'Run as the desktop browser user, without sudo. System commands request sudo individually.' >&2
    exit 1
  fi
  if ! command -v certutil >/dev/null 2>&1; then
    printf '%s\n' 'Install NSS tools first.' \
      'On Arch or CachyOS run sudo pacman -S nss.' \
      'On Debian run sudo apt install libnss3-tools.' \
      'On Fedora run sudo dnf install nss-tools.' >&2
    exit 1
  fi
  database_dir="$HOME/.local/share/pki/nssdb"
  if [ -d "$HOME/.pki/nssdb" ]; then
    database_dir="$HOME/.pki/nssdb"
  fi
  mkdir -p "$database_dir"
  if [ ! -f "$database_dir/cert9.db" ]; then
    certutil -N --empty-password -d "sql:$database_dir"
  fi
  certutil -A -d "sql:$database_dir" -t 'C,,' \
    -n "basaltwater CA $expected_sha256" -i "$certificate"
