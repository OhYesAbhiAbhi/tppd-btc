#!/bin/bash
# Install the PAXG bot from GitHub onto this server (separate from the BTC bots).
#
#   ~/deploy-paxg main        install the latest merged code (or a commit id / tag)
#   ~/deploy-paxg --check     does ~/paxg_bot match GitHub main? (changes nothing)
#
# Reads the repo with `git archive`, so it never changes the ~/tppd-repo checkout that ~/deploy uses.
# Runs the PAXG tests on this server first, backs up replaced files, never touches .env or data/.
# Restarting while a cycle is open is safe: orders rest on Delta and the bot re-reads them on start.
set -u
BOT="${PAXG_BOT:-$HOME/paxg_bot}"; REPO="${PAXG_REPO:-$HOME/tppd-repo}"; PY="$BOT/.venv/bin/python"
fail() { echo "PAXG DEPLOY STOPPED - $*  (nothing was changed)"; exit 1; }

cd "$REPO" 2>/dev/null || fail "no repo at $REPO"
git fetch -q --tags --force origin 2>/dev/null || fail "cannot reach GitHub"
ARG="${1:-}"; [ -n "$ARG" ] || { echo "usage: ~/deploy-paxg main | <commit> | --check"; exit 1; }
REF="$ARG"; [ "$ARG" = "--check" ] && REF=main
SHA=$(git rev-parse --short=10 "origin/$REF" 2>/dev/null || git rev-parse --short=10 "$REF" 2>/dev/null) \
    || fail "unknown version '$REF'"

T=$(mktemp -d); git archive "$SHA" paxg | tar -x -C "$T" || fail "version $REF has no paxg/ folder"
CHANGED=""
for f in "$T"/paxg/*.py "$T"/paxg/*.html "$T"/paxg/requirements.txt "$T"/paxg/deploy/tppd-paxg-dash.service "$T"/paxg/deploy/install_dashboard.sh; do
    n=$(basename "$f"); cmp -s "$f" "$BOT/$n" || CHANGED="$CHANGED $n"
done
if [ "$ARG" = "--check" ]; then
    [ -z "$CHANGED" ] && echo "CHECK-OK: ~/paxg_bot matches $REF ($SHA)" || echo "DIFFERENT from $REF ($SHA):$CHANGED"
    exit 0
fi
[ -n "$CHANGED" ] || { echo "ALREADY-INSTALLED: ~/paxg_bot already matches $REF ($SHA)"; exit 0; }

mkdir -p "$BOT"
[ -x "$PY" ] || python3 -m venv "$BOT/.venv" || fail "could not create the Python venv (sudo apt install python3-venv)"
"$BOT/.venv/bin/pip" install -q -r "$T/paxg/requirements.txt" > /dev/null 2>&1 || fail "could not install Python libraries"
( cd "$T/paxg" && env BOT_ENV_FILE=/nonexistent "$PY" -m unittest test_paxg ) > "$T/tests.log" 2>&1 \
    || { tail -15 "$T/tests.log"; fail "tests failed on this server"; }
NT=$(grep -oE 'Ran [0-9]+ tests' "$T/tests.log" | awk '{print $2}')

B="$HOME/paxg_releases/before-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$B"
for n in $CHANGED; do [ -f "$BOT/$n" ] && cp -p "$BOT/$n" "$B/"; done
for n in $CHANGED; do src="$T/paxg/$n"; [ -f "$src" ] || src="$T/paxg/deploy/$n"; cp -p "$src" "$BOT/$n.new" && mv "$BOT/$n.new" "$BOT/$n"; done
[ -f "$BOT/.env" ] || { cp "$T/paxg/.env.example" "$BOT/.env"; chmod 600 "$BOT/.env"; echo "  created $BOT/.env from the example: fill in your keys"; }
cp "$T/paxg/deploy/deploy_paxg.sh" "$HOME/deploy-paxg.new" && chmod +x "$HOME/deploy-paxg.new" && mv "$HOME/deploy-paxg.new" "$HOME/deploy-paxg"
echo "$SHA $(TZ=Asia/Kolkata date '+%Y-%m-%d %H:%M IST')" > "$BOT/RELEASE"

BOTCHANGE=""; for n in $CHANGED; do case "$n" in dashboard.py|dashboard.html|tppd-paxg-dash.service|install_dashboard.sh|test_paxg.py) ;; *) BOTCHANGE=1 ;; esac; done
if [ -z "$BOTCHANGE" ]; then
    echo "PAXG-DEPLOY-OK $SHA. Tests: $NT passed. Only dashboard files changed: tppd-paxg not restarted ($(systemctl is-active tppd-paxg 2>/dev/null))"
elif systemctl list-unit-files tppd-paxg.service > /dev/null 2>&1 && [ "$(systemctl is-enabled tppd-paxg 2>/dev/null)" = "enabled" ]; then
    sudo systemctl restart tppd-paxg && sleep 3
    echo "PAXG-DEPLOY-OK $SHA. Tests: $NT passed. tppd-paxg: $(systemctl is-active tppd-paxg)"
else
    echo "PAXG-DEPLOY-OK $SHA. Tests: $NT passed. Service not installed yet:"
    echo "  sudo cp $T/paxg/deploy/tppd-paxg.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now tppd-paxg"
fi
if [ "$(systemctl is-enabled tppd-paxg-dash 2>/dev/null)" = "enabled" ]; then
    sudo systemctl restart tppd-paxg-dash && echo "  dashboard (tppd-paxg-dash): $(systemctl is-active tppd-paxg-dash)"
fi
echo "  files:$CHANGED   backup: $B"
