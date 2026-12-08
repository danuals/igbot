#!/usr/bin/env bash
# Update the IG bot code inside its container (keeps your .env and data). Run on the Proxmox host:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/danuals/igbot/main/update.sh)"
set -euo pipefail
REPO="${REPO:-danuals/igbot}"
CTID="${CTID:-$(pct list | awk '$NF=="igbot"{print $1}' | head -1)}"
[ -n "$CTID" ] || { echo "igbot container not found. Run with CTID=<id>"; exit 1; }
pct exec "$CTID" -- bash -c "curl -fsSL https://codeload.github.com/$REPO/tar.gz/main | tar xz --strip-components=1 -C /opt/igbot \
  && chown -R igbot:igbot /opt/igbot \
  && /opt/igbot/venv/bin/pip install -q -r /opt/igbot/requirements.txt \
  && systemctl restart igbot"
echo "Updated and restarted igbot in CT $CTID"
