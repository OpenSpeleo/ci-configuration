#!/bin/bash
# Remove OpenSpeleo scheduler workers for the current macOS login.
set -euo pipefail
[[ $(uname -s) == Darwin && $(id -u) != 0 ]] || { echo "Run this as the macOS runner user, without sudo." >&2; exit 1; }
base="$HOME/Library/Application Support/OpenSpeleo/scheduler"
agents="$HOME/Library/LaunchAgents"
domain="gui/$(id -u)"
prefix='org.openspeleo.scheduler.'
# Include loaded jobs whose plist has already been deleted.
loaded=$(launchctl list)
while read -r label; do
    [[ -n "$label" ]] || continue
    launchctl bootout "$domain/$label"
    echo "Stopped $label"
done < <(awk '$3 ~ /^org\.openspeleo\.scheduler\.[a-z0-9-]+\.[0-9]+$/ {print $3}' <<< "$loaded")
shopt -s nullglob
for plist in "$agents/$prefix"*.plist; do
    label=${plist##*/}
    [[ $label =~ ^org\.openspeleo\.scheduler\.[a-z0-9-]+\.[0-9]+\.plist$ ]] && rm -f -- "$plist"
done
rm -rf -- "$base" "/private/tmp/openspeleo-jobs-$(id -u)"
echo "Removed this account's OpenSpeleo scheduler workers, startup entries, credentials and job data."
