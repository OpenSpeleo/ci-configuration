#!/bin/sh
set -eu
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
case "$#:${1-}" in
    0:) exec python3 "$dir/install-scheduled-host.py" ;;
    1:update|1:shutdown|2:update)
        if [ "$#" = 2 ] && [ "$2" != --force ]; then
            echo "Usage: $0 [update [--force] | shutdown]" >&2; exit 2
        fi
        if [ ! -f "$dir/update-worker.py" ]; then
            tmp=$(mktemp "$dir/.worker-update.XXXXXX")
            trap 'rm -f "$tmp"' EXIT
            curl -fsSL https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/7b7de6b83eef615d2617bfdc7c612bba0224880b/scripts/update-worker.py -o "$tmp"
            digest=$(shasum -a 256 < "$tmp")
            [ "${digest%% *}" = 630746542b8af7d860e33439ebf6ce95d6a658324cdb03e83f76d26cd7ec3817 ] || { echo "Updater checksum mismatch" >&2; exit 1; }
            mv "$tmp" "$dir/update-worker.py"
        fi
        export OSPL_UPDATE_LAUNCHER="$dir/start.sh"
        if [ "$1" = update ]; then shift; fi
        exec python3 "$dir/update-worker.py" "$@"
        ;;
    *) echo "Usage: $0 [update [--force] | shutdown]" >&2; exit 2 ;;
esac
