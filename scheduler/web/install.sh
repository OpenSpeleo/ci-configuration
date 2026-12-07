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
    kit=$(mktemp -d)
    trap 'rm -rf "$kit"' EXIT
    trap 'exit 1' HUP INT TERM
    printf 'Dashboard username: ' >/dev/tty
    IFS= read -r username </dev/tty
    case "$username" in ''|*:*) echo "Invalid dashboard username." >&2; exit 1 ;; esac
    curl -fsS --user "$username" \
        '{{ origin }}/setup/download/'"$platform" -o "$kit/worker.zip"
    unzip -qo "$kit/worker.zip" -d "$kit"
    rm "$kit/worker.zip"
    chmod +x "$kit/ospl-worker"
    "$kit/ospl-worker" install </dev/tty
)
install_worker
