#!/bin/sh
set -eu
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
case "$#:${1-}" in
    0:) exec python3 "$dir/install-scheduled-host.py" ;;
    1:uninstall) exec python3 "$dir/update-worker.py" uninstall ;;
    1:update|1:shutdown|2:update)
        if [ "$#" = 2 ] && [ "$2" != --force ]; then
            echo "Usage: $0 [update [--force] | shutdown | uninstall]" >&2; exit 2
        fi
        if [ ! -f "$dir/update-worker.py" ] || ! python3 "$dir/update-worker.py" --help | grep -q -- --force; then
            tmp=$(mktemp "$dir/.worker-update.XXXXXX")
            trap 'rm -f "$tmp"' EXIT
            curl -fsSL https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/a1405e776eb10f6fc95545cb35bdba9296519c67/scripts/update-worker.py -o "$tmp"
            digest=$(shasum -a 256 < "$tmp")
            [ "${digest%% *}" = 77541fd50bed0238a30e74aab2e1801127d40879990a29d58a390a9884ced3ad ] || { echo "Updater checksum mismatch" >&2; exit 1; }
            mv "$tmp" "$dir/update-worker.py"
        fi
        export OSPL_UPDATE_LAUNCHER="$dir/start.sh"
        if [ "$1" = update ]; then shift; fi
        exec python3 "$dir/update-worker.py" "$@"
        ;;
    *) echo "Usage: $0 [update [--force] | shutdown | uninstall]" >&2; exit 2 ;;
esac
