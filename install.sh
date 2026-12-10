#!/usr/bin/env bash
# IG NAS100 bot - Proxmox installer. Run this ON THE PROXMOX HOST shell as root:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/danuals/igbot/main/install.sh)"
# Creates a small Debian LXC ("igbot"), installs the bot, asks for your IG DEMO details,
# tests the connection and starts it in PAPER mode (no real orders).
set -euo pipefail

CTID="${CTID:-$(pvesh get /cluster/nextid)}"
STORAGE="${STORAGE:-local-lvm}"          # where the container disk goes
TSTORE="${TSTORE:-local}"                # where templates are stored
BRIDGE="${BRIDGE:-vmbr0}"
REPO="${REPO:-danuals/igbot}"
HOSTNAME_CT="igbot"

say() { echo -e "\n\033[1;36m==> $*\033[0m"; }

command -v pct >/dev/null || { echo "Run this on the Proxmox host (pct not found)."; exit 1; }

say "Finding Debian template"
pveam update >/dev/null || true
TEMPLATE=$(pveam available --section system | awk '{print $2}' | grep -E '^debian-1[2-9]-standard' | grep "_$(dpkg --print-architecture)\.tar" | sort -V | tail -1)
[ -n "$TEMPLATE" ] || { echo "No Debian template found"; exit 1; }
if ! pveam list "$TSTORE" | grep -q "$TEMPLATE"; then
  say "Downloading $TEMPLATE"
  pveam download "$TSTORE" "$TEMPLATE"
fi

say "Creating container $CTID ($HOSTNAME_CT) on $STORAGE"
pct create "$CTID" "$TSTORE:vztmpl/$TEMPLATE" \
  --hostname "$HOSTNAME_CT" --cores 1 --memory 512 --swap 512 \
  --rootfs "$STORAGE:4" --net0 "name=eth0,bridge=$BRIDGE,ip=dhcp" \
  --unprivileged 1 --features nesting=1 --onboot 1 --start 1

say "Waiting for network"
for i in $(seq 1 30); do
  pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 && break
  sleep 2
done

say "Installing Python"
pct exec "$CTID" -- bash -c "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq python3 python3-venv ca-certificates curl tzdata >/dev/null"

say "Downloading bot from GitHub ($REPO)"
pct exec "$CTID" -- bash -c "useradd -r -m -d /opt/igbot -s /usr/sbin/nologin igbot 2>/dev/null || true; mkdir -p /opt/igbot"
pct exec "$CTID" -- bash -c "curl -fsSL https://codeload.github.com/$REPO/tar.gz/main | tar xz --strip-components=1 -C /opt/igbot"

say "Installing Python packages (takes a minute)"
pct exec "$CTID" -- bash -c "python3 -m venv /opt/igbot/venv && /opt/igbot/venv/bin/pip install -q --upgrade pip && /opt/igbot/venv/bin/pip install -q -r /opt/igbot/requirements.txt"
pct exec "$CTID" -- bash -c "cd /opt/igbot && venv/bin/python test_bot.py >/dev/null && echo 'offline tests passed'"

say "Installing service"
pct exec "$CTID" -- bash -c 'cat > /etc/systemd/system/igbot.service <<EOF
[Unit]
Description=IG NAS100 trend bot
After=network-online.target
Wants=network-online.target

[Service]
User=igbot
WorkingDirectory=/opt/igbot
ExecStart=/opt/igbot/venv/bin/python -u main.py run
Restart=always
RestartSec=300

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload'

# ------------------------------------------------------------------ credentials
ENVF=$(mktemp); chmod 600 "$ENVF"
writeenv() {   # writes all settings to the container's .env
  {
    printf 'IG_API_KEY=%s\nIG_USERNAME=%s\nIG_PASSWORD=%s\nIG_ACC_TYPE=DEMO\n' "$K" "$U" "$P"
    printf 'IG_ACCOUNT_ID=%s\nIG_EPIC=%s\nPOINT_VALUE=1\nSIZE_STEP=0.01\n' "${A:-}" "${E:-IX.D.NASDAQ.IFD.IP}"
    printf 'MODE=paper\nRISK_PER_TRADE=%s\nUSE_TRAIL=true\n' "${R:-10}"
    printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\n' "${TT:-}" "${TC:-}"
  } > "$ENVF"
  pct push "$CTID" "$ENVF" /opt/igbot/.env --perms 600
}

say "IG DEMO account details (create the API key while logged into the DEMO account)"
read -rp  "IG API key: " K
read -rp  "IG username: " U
read -rsp "IG password: " P; echo
writeenv
RUN="cd /opt/igbot && venv/bin/python main.py"

say "Your IG accounts"
pct exec "$CTID" -- bash -c "$RUN accounts" || { echo "Login failed - check the details, then edit /opt/igbot/.env inside CT $CTID"; exit 1; }
read -rp "Account ID to use (pick the SPREADBET one): " A

say "US Tech 100 markets"
writeenv
pct exec "$CTID" -- bash -c "$RUN find-epic US Tech 100" || true
read -rp "Epic to trade - pick the DFB one [IX.D.NASDAQ.IFD.IP]: " E

read -rp "Risk per trade in GBP [10]: " R
read -rp "Telegram bot token (Enter to skip): " TT
TC=""
[ -n "$TT" ] && read -rp "Telegram chat ID: " TC
writeenv
rm -f "$ENVF"

pct exec "$CTID" -- bash -c "chown -R igbot:igbot /opt/igbot && chmod 600 /opt/igbot/.env"

say "Testing connection and downloading 15 days of history"
pct exec "$CTID" -- bash -c "cd /opt/igbot && runuser -u igbot -- venv/bin/python main.py check"

say "Starting bot in PAPER mode"
pct exec "$CTID" -- systemctl enable --now igbot
sleep 3
pct exec "$CTID" -- systemctl --no-pager status igbot | head -5 || true

cat <<EOM

Done. Container $CTID ($HOSTNAME_CT) is running the bot in PAPER mode.
It trades 14:40-20:55 UK time on full NYSE days and sends you a message for each simulated trade.

Useful commands (on the Proxmox host):
  pct exec $CTID -- journalctl -u igbot -f                       # live log
  pct exec $CTID -- nano /opt/igbot/.env                         # change settings
  pct exec $CTID -- systemctl restart igbot                      # apply changes
  bash -c "\$(curl -fsSL https://raw.githubusercontent.com/danuals/igbot/main/update.sh)"   # update bot code
  pct exec $CTID -- sqlite3 /opt/igbot/data/bars.sqlite 'select * from trades'   # (apt install sqlite3)
EOM
