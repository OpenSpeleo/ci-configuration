#!/bin/sh
# The function call at the end lets sh read the complete script before installing.
install_worker() (
    set -eu
    case "$(uname -s):$(uname -m)" in
        Darwin:arm64) platform=macos ;;
        Linux:x86_64) platform=linux ;;
        *) echo "Supported Unix workers: Apple Silicon macOS and Linux x64." >&2; exit 1 ;;
    esac
    umask 077
    mkdir -p ./ospl-worker
    cd ./ospl-worker
    zip=$(mktemp "./.ospl-worker.XXXXXXXX")
    trap 'rm -f "$zip"' EXIT
    trap 'exit 1' HUP INT TERM
    printf 'Dashboard username: ' >/dev/tty
    IFS= read -r username </dev/tty
    case "$username" in ''|*:*) echo "Invalid dashboard username." >&2; exit 1 ;; esac
    curl -fsS --user "$username" \
        '{{ origin }}/setup/download/'"$platform" -o "$zip"
    entries=$(unzip -Z1 "$zip")
    printf '%s\n' "$entries" | while IFS= read -r name; do
        if [ -e "./$name" ] || [ -L "./$name" ]; then
            echo "File already exists: $PWD/$name. To retry from the parent folder, run ./ospl-worker/ospl-worker install." >&2
            exit 1
        fi
    done
    unzip -qn "$zip"
    rm "$zip"
    trap - EXIT
    chmod +x ./ospl-worker
    printf 'Worker extracted to %s/ospl-worker\n' "$PWD"
    ./ospl-worker install </dev/tty
)
install_worker
