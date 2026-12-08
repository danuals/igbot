# igbot

NAS100 intraday trend-following bot for the IG API, packaged as a Proxmox LXC installer.

Strategy: the viewer strategy from Algovibes' "A Viewer Built a Day Trading Strategy I Couldn't Break"
(noise band + efficiency ratio + EMA16 trend + 8-bar breakout, 2×ATR initial stop, 3.5×ATR trail,
15:55 NY time exit), as documented in the independent replication at
https://github.com/Darthh/NasdaqBacktests.

## Install (Proxmox host shell)

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/danuals/igbot/main/install.sh)"
```

Creates a Debian LXC called `igbot`, installs the bot, asks for your IG **demo** details,
tests the connection and starts it in **paper** mode (simulated trades, notifications only).

## Update

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/danuals/igbot/main/update.sh)"
```

## Settings

`/opt/igbot/.env` inside the container (`pct exec <id> -- nano /opt/igbot/.env`, then
`pct exec <id> -- systemctl restart igbot`). `MODE=live` places real orders. See `.env.example`.

## Useful

```bash
pct exec <id> -- journalctl -u igbot -f     # live log
```

Research project, not financial advice. Spread bets and CFDs are leveraged and most retail accounts lose money.
