#!/bin/bash
# One-time setup of the PAXG investor dashboard. Run AFTER `~/deploy-paxg main` has installed dashboard.py:
#     sudo bash ~/paxg_bot/install_dashboard.sh
# Safe to run again. Never touches tppd-paxg, its orders or its data; the page only reads data/paxg.db.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
BOT=/home/ubuntu/paxg_bot; PY=$BOT/.venv/bin/python; ENV=$BOT/.env; CF=/etc/caddy/Caddyfile
[ -f "$BOT/dashboard.py" ] && [ -f "$BOT/dashboard.html" ] || { echo "run ~/deploy-paxg main first"; exit 1; }

echo "1/3 private link token"
if ! grep -qE '^PAXG_DASH_TOKEN=.{16,}' "$ENV" 2>/dev/null; then
    grep -q '^PAXG_DASH_TOKEN=' "$ENV" && { echo "PAXG_DASH_TOKEN in $ENV is too short (16+ characters): fix or delete that line, then run again"; exit 1; }
    TOKEN=$(sudo -u ubuntu "$PY" "$BOT/dashboard.py" new-token)
    printf '\n# Investor dashboard: secret part of the link (change it to revoke old links)\nPAXG_DASH_TOKEN=%s\n' "$TOKEN" >> "$ENV"
fi
TOKEN=$(grep -E '^PAXG_DASH_TOKEN=' "$ENV" | tail -1 | cut -d= -f2-)

echo "2/3 service tppd-paxg-dash"
install -m 644 "$BOT/tppd-paxg-dash.service" /etc/systemd/system/tppd-paxg-dash.service
systemctl daemon-reload
systemctl enable tppd-paxg-dash >/dev/null 2>&1
systemctl restart tppd-paxg-dash

echo "3/3 web address /paxg/* on the existing site"
if ! grep -q "127.0.0.1:8097" "$CF"; then
    cp "$CF" "$CF.bak-paxg"
    "$PY" - "$CF" <<'PYX'
import sys
p = sys.argv[1]; s = open(p).read()
block = "\thandle /paxg/* {\n\t\treverse_proxy 127.0.0.1:8097\n\t}\n"
i = s.index("3-106-111-8.sslip.io {") + len("3-106-111-8.sslip.io {\n")
open(p, "w").write(s[:i] + block + s[i:])
PYX
    if caddy validate --config "$CF" --adapter caddyfile >/dev/null 2>&1; then systemctl reload caddy
    else cp "$CF.bak-paxg" "$CF"; echo "Caddy check failed: /paxg NOT added (old file restored)"; exit 1; fi
fi
sleep 2
CODE=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:8097/paxg/$TOKEN" || true)
echo
echo "PAXG-DASH-OK  service: $(systemctl is-active tppd-paxg-dash)  local check: HTTP $CODE  bot: $(systemctl is-active tppd-paxg) (untouched)"
echo "  investor link: https://3-106-111-8.sslip.io/paxg/$TOKEN"
