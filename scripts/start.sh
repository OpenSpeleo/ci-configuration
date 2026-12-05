#!/bin/sh
set -eu
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
case "$#:${1-}" in
    0:) exec python3 "$dir/install-scheduled-host.py" ;;
    1:update)
        if [ ! -f "$dir/update-worker.py" ]; then
            tmp=$(mktemp "$dir/.worker-update.XXXXXX")
            trap 'rm -f "$tmp"' EXIT
            curl -fsSL https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/03cb0a63a9758dacd0cf19eefc441290d27a69fe/scripts/update-worker.py -o "$tmp"
            digest=$(shasum -a 256 < "$tmp")
            [ "${digest%% *}" = 24924e3722c7b5d4ba0bc73892ac765842b3d78e476f691c60a26731027be00a ] || { echo "Updater checksum mismatch" >&2; exit 1; }
            mv "$tmp" "$dir/update-worker.py"
        fi
        export OSPL_UPDATE_LAUNCHER="$dir/start.sh"
        exec python3 "$dir/update-worker.py"
        ;;
    *) echo "Usage: $0 [update]" >&2; exit 2 ;;
esac
