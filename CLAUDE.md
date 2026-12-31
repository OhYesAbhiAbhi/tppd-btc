# TPPD BTC — rules for working in this repo

This repo is the master copy of the code that trades real money on Delta Exchange India,
running on Abhineet's AWS Lightsail server (3.106.111.8, user `ubuntu`, code in `~/btc_bot`).

## Layout
- `server/` — the server's `~/btc_bot` code, file for file. `condor.py` is the live nightly strangle
  (service `tppd-condor`). `btc_pnl.py` = P&L calendar page (`tppd-pnl`), `collector.py` = market data
  recorder (`tppd-collector`), `thursday_paper.py` = Thursday tracker (`tppd-thursday`: A/B/C on paper, strategy B also live, THU_LIVE_LOTS), `bias_trader.py` = option-flow bias trade (`tppd-bias`: live Thursdays, paper other nights; also the wide 0.10-delta strangle on skipped nights, LIVE from 22 Dec 2026 with BIAS_WIDE_MODE=live, 200 lots, stop at 1x premium, live only if last-hour vol <= 60% (BIAS_WIDE_MAX_RV1), each leg bought back once its ask <= 1.5 (BIAS_WIDE_LEG_TP)), `vol_ping.py` = hourly
  cron. `bot.py` = the old intraday bot (`tppd-btc`).
- `deploy/` — systemd units, Caddyfile and the BTC crontab line, as on the server.
- `paxg/` — the PAXG ladder bot (service `tppd-paxg`, server folder `~/paxg_bot`, own `.env`). Deployed with
  `~/deploy-paxg main`, not `~/deploy`; tests: `cd paxg && python -m unittest test_paxg`. See `paxg/README.md`.

## Hard rules
1. **Never commit secrets.** No `.env`, API keys/secrets, Telegram tokens, P&L page keys, trade data,
   logs or state files. `.env.example` holds names only.
2. **Every change goes through a branch + pull request**, with tests passing on GitHub (Actions) before
   merge. Never push straight to `main` except repo housekeeping.
3. **Tests first.** Each behaviour change ships with tests; the full suite in `server/` must stay green
   (`cd server && python -m unittest test_condor test_partner test_btc_pnl test_collector test_thursday test_bias test_bot`).
4. **Install window:** anything that restarts `tppd-condor` is installed only between **11:35 and 22:25
   IST**, and never while a position is open. Deploy tooling must refuse outside that window.
5. **Releases are tags** (`r1`, `r2`, …). The server creates and pushes them itself when it deploys
   (this Claude session cannot push tags). r1 = the 9 Nov 2026 snapshot.
6. Plain-language summaries for Abhineet: what changes for trading, what to paste, what he should see.

## Deploying (on the server, browser SSH)
- `~/deploy main` — install the latest merged code; `~/deploy r3` — install / roll back to a release.
- `~/deploy --check` — does the server match GitHub? `~/deploy --status` — installed release, services.
- It refuses 22:25–11:35 IST or while `tppd-condor` holds a position (when tppd-condor must restart),
  runs every test on the server, backs up replaced files to `~/btc_releases/`, restarts only affected
  services, and writes `~/btc_bot/RELEASE`. It never touches `.env`, data or systemd units.

## Current live settings (owner's .env, not in git)
Strangle, 200 lots, $180 stop ($0.90/lot), vol switch, dampened entry 22:30–11:30 IST, 10-min dip confirm,
2% drift exit, skip Thursdays (Thursday instead: live strategy B, 0.30-delta strangle bought and held, THU_LIVE_LOTS=100, from 24 Dec 2026, only when 24h vol > 40% and Binance OI +1.5% in 24h; sold at 12:00 IST if worth < 0.7x its cost, THU_LIVE_NOON_EXIT), hot-night skip (`CONDOR_VOL_SKIP_RV`, 24h vol > 50%), Fed-day skip (`CONDOR_FED_SKIP`).
