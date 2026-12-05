#!/bin/sh
set -eu
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
case "$#:${1-}" in
    0:) exec python3 "$dir/install-scheduled-host.py" ;;
    1:update)
        if [ ! -f "$dir/update-worker.py" ]; then
            tmp=$(mktemp "$dir/.worker-update.XXXXXX")
            trap 'rm -f "$tmp"' EXIT
            curl -fsSL https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/f6d141a969a5e2a2102a644aa01563f9d6aad2c9/scripts/update-worker.py -o "$tmp"
            digest=$(shasum -a 256 < "$tmp")
            [ "${digest%% *}" = b922651c17e7a774de05ff68d7f6329b13105d7c91cd704895cf1ca99dbf27fc ] || { echo "Updater checksum mismatch" >&2; exit 1; }
            mv "$tmp" "$dir/update-worker.py"
        fi
        export OSPL_UPDATE_LAUNCHER="$dir/start.sh"
        exec python3 "$dir/update-worker.py"
        ;;
    *) echo "Usage: $0 [update]" >&2; exit 2 ;;
esac
