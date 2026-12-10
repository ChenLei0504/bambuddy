#!/bin/sh
# One-time import of the verified standalone CN session. Never change the probe.
set -eu
umask 077
[ "$(id -u)" = 0 ] && [ "$(uname -m)" = aarch64 ] || exit 1
src=/root/.local/share/plate-queue-cn-probe
base=/opt/bambuddy-cloud
[ -d "$src" ] && [ ! -L "$src" ] && [ -f "$src/obn.conf" ] || exit 1
[ ! -L "$base" ] || exit 1
install -d -m 0700 -o root -g root "$base"
if [ -e "$base/private" ] || [ -L "$base/private" ]; then
    echo "Session already prepared. Refusing to overwrite."
    exit 1
fi
[ -z "$(find "$src" ! -type f ! -type d -print -quit)" ] || exit 1
install -d -m 0700 -o 1000 -g 1000 "$base/status"
tmp=$(mktemp -d "$base/import.XXXXXX")
cp -a "$src/." "$tmp/"
chown -R 1000:1000 "$tmp"
chmod -R go-rwx "$tmp"
mv -T "$tmp" "$base/private"
echo 'Prepared isolated session. The original probe is unchanged.'
