#!/usr/bin/bash
# Run from a reviewed source tree as root. Never run Git or user tools as root.
set -euo pipefail
export PATH=/usr/bin:/bin
umask 022
cd -- "$(dirname -- "$0")/../.."
target=/usr/local/lib/basaltwater-cachyos-cleanup
unit=basaltwater-cachyos-cleanup@
package_flags=()
if [[ $# == 1 && $1 == --compact-packages ]]; then
    package_flags=(--compact)
elif [[ $# != 0 ]]; then
    echo 'Usage: install.sh [--compact-packages]' >&2
    exit 2
fi
if [[ $EUID != 0 || -z ${SUDO_USER:-} || ! -x /usr/bin/pacsort || ! -x /usr/bin/setpriv ]]; then
    echo 'Run with sudo from the desktop account after installing pacman-contrib and util-linux.' >&2
    exit 1
fi
if [[ -L $target || ( -e $target && ! -f $target/.managed ) ]]; then
    echo "Refusing to replace unmanaged $target" >&2
    exit 1
fi
stage=$(mktemp -d "$target.XXXXXXXX")
trap 'rm -rf --one-file-system -- "$stage"' EXIT
install -Dm644 -t "$stage/lib" lib/*.py
install -Dm644 -t "$stage/lib/agent" lib/agent/{__init__,disposable_artifacts,lifespans,project_cleanup,storage,storage_inventory,task_storage}.py
install -Dm644 -t "$stage/common" common/cachyos_cleanup.py
install -Dm644 -t "$stage/common/service_tools" common/service_tools/{user_cache_launcher,user_cache_maintenance,cachyos_weekly_maintenance}.py
touch "$stage/.managed"
if (( ${#package_flags[@]} )); then
    touch "$stage/.compact-packages"
fi
chmod 755 "$stage"
python3 -I "$stage/common/cachyos_cleanup.py" --dry-run "${package_flags[@]}"
python3 -I "$stage/common/service_tools/user_cache_launcher.py" --user "$SUDO_USER" --dry-run
python3 -I "$stage/common/service_tools/cachyos_weekly_maintenance.py" --help >/dev/null
systemd-analyze verify "scripts/cachyos-cleanup/$unit.service" "scripts/cachyos-cleanup/$unit.timer"
if [[ -d $target ]]; then
    mv --exchange --no-copy -T "$stage" "$target"
else
    mv -T "$stage" "$target"
fi
install -m644 -t /etc/systemd/system "scripts/cachyos-cleanup/$unit.service" "scripts/cachyos-cleanup/$unit.timer"
systemctl daemon-reload
systemctl enable --now "$unit$SUDO_USER.timer"
