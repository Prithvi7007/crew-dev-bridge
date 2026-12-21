#!/bin/sh
# Independently reviewed, manual root installation. Does not activate a release.
set -eu
umask 077
[ "$(id -u)" = 0 ] || { echo "Run as the VPS administrator"; exit 1; }
[ "$#" = 0 ] || { echo "This installer accepts no arguments"; exit 1; }
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
root=$(CDPATH= cd -- "$here/../.." && pwd -P)
# Install only from a root-owned, independently reviewed clean checkout; never auto-pull or run the bridge.
[ "$(stat -c %u "$root")" = 0 ] && [ "$(stat -c %u "$root/.git")" = 0 ] || { echo "Use an independently reviewed root-owned checkout"; exit 1; }
[ -z "$(git -C "$root" status --porcelain)" ] || { echo "Review a clean checkout first"; exit 1; }
[ "$(git -C "$root" rev-parse --show-toplevel)" = "$root" ] || exit 1
/usr/bin/python3 -I -m py_compile "$root/host/crew_ai_release_agent.py"
for path in /usr/local/lib/crew-ai-release /etc/crew-ai-release /var/lib/crew-ai-release /var/backups/crew-ai-release; do
  [ ! -e "$path" ] && [ ! -L "$path" ] || { echo "Existing release infrastructure requires operator review: $path"; exit 1; }
done
[ ! -e /etc/systemd/system/crew-ai-release.service ] && [ ! -L /etc/systemd/system/crew-ai-release.service ] || exit 1
install -d -o root -g root -m 0755 /usr/local/lib/crew-ai-release
install -d -o root -g root -m 0700 /etc/crew-ai-release /var/lib/crew-ai-release /var/lib/crew-ai-release/inbox /var/backups/crew-ai-release
install -o root -g root -m 0644 "$root/host/crew_ai_release_agent.py" /usr/local/lib/crew-ai-release/crew_ai_release_agent.py
install -o root -g root -m 0644 "$here/crew-ai-release.service" /etc/systemd/system/crew-ai-release.service
install -o root -g root -m 0600 "$here/approved-v0186.example.json" /etc/crew-ai-release/approved.example.json
systemctl daemon-reload
echo "Installed only; no deployment started. Review the root-owned approval manifest and run plan."
