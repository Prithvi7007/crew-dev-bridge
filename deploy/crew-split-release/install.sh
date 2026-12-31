#!/bin/sh
# Manual independent administrator install. Never call through the Bridge VPS broker.
set -eu
umask 077
[ "$(id -u)" = 0 ] && [ "$#" = 0 ] || { echo 'Run as root from the reviewed checkout, with no arguments.' >&2; exit 1; }
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
root=$(CDPATH= cd -- "$here/../.." && pwd -P)
[ "$(stat -c %u "$root")" = 0 ] && [ "$(stat -c %u "$root/.git")" = 0 ] || exit 1
[ "$(git -C "$root" rev-parse --show-toplevel)" = "$root" ] || exit 1
[ "$(git -C "$root" symbolic-ref --short HEAD)" = main ] || { echo 'Use independently reviewed merged main.' >&2; exit 1; }
[ -z "$(git -C "$root" status --porcelain)" ] || { echo 'Clean reviewed checkout required.' >&2; exit 1; }
getent group 986 >/dev/null
for p in /usr/local/lib/crew-split-release /etc/crew-split-release /var/lib/crew-split-release /etc/systemd/system/crew-split-release.service; do
  [ ! -e "$p" ] && [ ! -L "$p" ] || { echo "Existing installation requires operator review: $p" >&2; exit 1; }
done
# A Bridge compose mount may have created an empty root-owned runtime directory.
if [ -e /run/crew-split-release ] || [ -L /run/crew-split-release ]; then
  [ -d /run/crew-split-release ] && [ ! -L /run/crew-split-release ] && [ "$(stat -c %u /run/crew-split-release)" = 0 ] &&
  [ -z "$(ls -A /run/crew-split-release)" ] || exit 1
fi
/usr/bin/python3 -I -c 'import ast,sys; ast.parse(open(sys.argv[1], encoding="utf8").read())' "$root/host/crew_split_release_agent.py"
install -d -o root -g root -m 0755 /usr/local/lib/crew-split-release
install -d -o root -g root -m 0700 /etc/crew-split-release
install -d -o root -g 986 -m 0700 /var/lib/crew-split-release
install -d -o root -g 986 -m 0750 /run/crew-split-release
install -o root -g root -m 0644 "$root/host/crew_split_release_agent.py" /usr/local/lib/crew-split-release/crew_split_release_agent.py
install -o root -g root -m 0644 "$here/crew-split-release.service" /etc/systemd/system/crew-split-release.service
install -o root -g root -m 0600 "$here/approved.example.json" /etc/crew-split-release/approved.example.json
systemctl daemon-reload
systemctl enable --now crew-split-release.service
systemctl is-active --quiet crew-split-release.service
echo 'Installed idle release agent. No approval or deployment was created. Recreate only the Bridge container from reviewed main to expose the fixed tools.'
