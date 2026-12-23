#!/usr/bin/env bash
# Fetch the app builds of apps/VERSION from GitHub, check them, sign the Android app here and publish all of them on /get/.
# Does nothing when that version is already published. Run as root (update.sh calls it).
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
V="$(tr -d '[:space:]' < "$APP_DIR/apps/VERSION")"
[ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("version"))' "$APP_DIR/releases/latest.json" 2>/dev/null)" = "$V" ] && { echo "  apps $V are already published"; exit 0; }
URL="$(git -C "$APP_DIR" remote get-url origin | sed -E 's#^git@github.com:#https://github.com/#; s#\.git$##; s#https://[^@/]*@#https://#')/releases/download/apps-v$V"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
curl -fsSL -o "$T/SHA256SUMS" "$URL/SHA256SUMS" || { echo "  apps $V are not built yet"; exit 0; }
grep -qvE '^[0-9a-f]{64}  zohra-wallet[a-z0-9.-]*$' "$T/SHA256SUMS" && { echo "unexpected names in the checksum list"; exit 1; }
while read -r _ f; do curl -fsSL --retry 3 -o "$T/$f" "$URL/$f"; done < "$T/SHA256SUMS"
(cd "$T" && sha256sum -c --quiet SHA256SUMS) || { echo "a download is damaged"; exit 1; }
command -v apksigner >/dev/null && command -v keytool >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends apksigner default-jre-headless >/dev/null
chown -R awwallet:awwallet "$T"
cd "$APP_DIR/backend" && sudo -u awwallet "$APP_DIR/.venv/bin/python" -m aw.cli publish-apps "$T" "$V"
