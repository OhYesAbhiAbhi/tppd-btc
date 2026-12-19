# PAXG ladder bot (Delta Exchange India, PAXGUSD perpetual)

One process, three strategies on the same live PAXGUSD price. Every trade goes to `data/paxg.db`,
and a daily summary (IST day) compares them.

| Name | What it does | Orders |
|---|---|---|
| `live8` | **$8 fixed step.** Short 1 lot at market. Limit buy (whole short) $8 below and limit sell (next step) $8 above the **most recent sell fill**. | Real (Mihir's account) |
| `paper7` | Same, with a $7 step. | Never (simulated) |
| `widen8` | First step $8, each next step 15% wider ($8, $9.20, $10.58 …). Buy target = **average short price − $6**, re-placed after every sell fill. | Never (simulated) |

1 lot = 0.001 PAXG. Ladder (lots sold / whole short bought back):
1/1, 3/4, 7/11, 15/26, 32/58, 69/127, 147/274, 314/588, 671/1259, 1434/2693, 3064/5757, 6546/12303, 13985/26288.
At the last step only the buy rests. **No stop loss, no time exit, loops forever.** `LADDER_MULT=2` doubles every step.

**Sell fills** → cancel the buy, step up, new pair from that sell's fill price.

**Price jumps through a step (`TARGET_FROM=planned`, default).** If the price has already passed a step's
level when the bot places that sell, it fills at once at the market price (e.g. 69 lots at 3808.30 instead
of 3794.50 on 10 Dec). The next sell still goes $8 above that real fill, but the buy-back goes $8 below the
step's **planned** level (3786.50), not below the fill (3800.30). Below the fill it sat above the average
short and the cycle closed at a loss (cycle 303, -$0.70). `TARGET_FROM=fill` restores the old rule.
**Buy fills** → cancel the sell, cycle done, start again (subject to the filter below).

### Entry filter (optional, OFF by default)
With `HA_FILTER=true`, a new cycle starts only when the last **completed 15-minute Heikin Ashi candle is not
bullish** (HA close ≤ HA open). In the 6-year backtest this doubled profit on $8 and avoided the April 2024
spike. It never touches a cycle that is already open. Default is off: a new cycle starts right after each target.

### Partial fills
- **Sell partly filled:** the filled lots count at once; the order keeps resting. The step only moves up
  once all of that step's lots are sold.
- **Buy partly filled:** the cycle is ending. The sell is cancelled immediately; the buy keeps resting for
  `PARTIAL_CLOSE_SECONDS` (120 s), then whatever is still short is bought at market (reduce-only).
- **Buy fills while a sell was part-filled:** the few extra lots are bought at market straight away.
- An order cancelled by hand is placed again on the next check (every 3 s).
- A failed order read is an exchange error (back off 60 s and retry). The order is only placed again once
  Delta confirms it is no longer open. (Before this, a failed read left duplicate step sells resting.)
- Every 30 s the bot cancels any order of its own for the current cycle that it is not tracking and books
  what it filled; it sends a WARNING if Delta's short differs from its own count.

### Checking the books against Delta
`python reconcile.py` lists every Delta fill since go-live that the bot never booked, per cycle, with the
corrected PnL. `python reconcile.py --apply` books them (backs up `data/paxg.db` first) so the dashboard
shows the true numbers.

### Restarts
State is saved every 3 s (`data/state_<name>.json`). Orders rest on Delta while the bot is down; on start
it re-reads them by id and the position, and catches up on fills it missed. If the state file is lost but
the account is short PAXG, it **adopts** the short (step from size, reference from its resting order prices
or the entry price). So **don't trade PAXGUSD by hand on the same account** — use a sub-account if you want to.

### Fees and PnL
0.01% maker and taker + 18% GST, booked per fill. Funding is not included in the bot's PnL
(it is small for a short at today's rates, and Delta's statement has it).

### Margin note (from Delta's product data)
100x is only allowed up to $50,000 notional on PAXGUSD; margin rises above that. At $3,650/PAXG that is
around step 11 (12,303 lots ≈ $45k); step 12 (26,288 lots ≈ $96k) needs more than 1% margin.

## Files
| File | Purpose |
|---|---|
| `paxg_bot.py` | Main loop, `--status`, `--report` |
| `ladder.py` | The ladder engine (same code drives live and paper) |
| `exchange.py` | `LiveExchange` (Delta orders) and `SimExchange` (paper fills) |
| `heikin.py` | 15m Heikin Ashi entry filter |
| `store.py` | SQLite trade log, daily peaks, daily summary |
| `reconcile.py` | Compare the trade log with Delta's fills; book missed fills |
| `delta_client.py` | Signed Delta client (copied from `server/`, plus orders/position/leverage calls) |
| `config.py` | All settings; override in `.env` |
| `test_paxg.py` | offline tests (no keys, no network) |
| `deploy/` | systemd unit and `deploy_paxg.sh` |

## Setup on the Lightsail server (same box as the BTC bots)
Runs from its own folder `~/paxg_bot` with its own venv, `.env` and service `tppd-paxg`. It does not touch
`~/btc_bot`, and `~/deploy` (the BTC deploy) ignores the `paxg/` folder.

```bash
# once, after this is merged (browser SSH):
cd ~/tppd-repo && git fetch -q origin && git show origin/main:paxg/deploy/deploy_paxg.sh > ~/deploy-paxg && chmod +x ~/deploy-paxg
~/deploy-paxg main               # makes ~/paxg_bot, venv, runs the tests, creates .env from the example
nano ~/paxg_bot/.env             # paste MIHIR's key + secret (LIVE_MODE=live trades real money)
cd ~/paxg_bot && .venv/bin/python paxg_bot.py --status      # price, HA filter, each strategy. Never trades.
sudo cp ~/tppd-repo/paxg/deploy/tppd-paxg.service /etc/systemd/system/   # or the path deploy-paxg printed
sudo systemctl daemon-reload && sudo systemctl enable --now tppd-paxg
journalctl -u tppd-paxg -f       # live log;  also ~/paxg_bot/data/paxg.log
```

**Which account:** live8 trades on **Mihir's Delta Exchange India account**. In Mihir's account, create an API
key with *Read* + *Trading*, whitelisted for the Lightsail static IP (3.106.111.8), and paste it into
`~/paxg_bot/.env` on the server (`DELTA_API_KEY`, `DELTA_API_SECRET`, `ACCOUNT_LABEL=Mihir`). Nowhere else:
not in git, chat or Telegram. The bot never prints the key. The BTC bots keep their own key in `~/btc_bot/.env`.
The paper strategies only read public prices, so they need no account. Mihir's account needs USD margin for
the ladder, and no manual PAXGUSD trades on it while the bot runs.
A testnet key from `demo.delta.exchange` works only with `DELTA_ENV=testnet` (PAXGUSD is listed there too).

### Modes
`LIVE_MODE=live` (default) trades live8 with real orders on Mihir's account; the $7 and widening
strategies always stay on paper. `LIVE_MODE=paper` simulates live8 too; `DELTA_ENV=testnet` needs a demo key.
Switching `LIVE_MODE` drops the old mode's open cycle for live8 on restart, so a paper cycle is never
treated as a real one.

After editing `.env`: `sudo systemctl restart tppd-paxg`. Updates later: `~/deploy-paxg main`.

### Daily use
- `cd ~/paxg_bot && .venv/bin/python paxg_bot.py --status` — where each strategy is now.
- `.venv/bin/python paxg_bot.py --report` — every day's summary so far, and `data/trades_export.csv` with every trade.
- `data/daily_summary.csv` gets one row per strategy at each IST midnight (also sent to Telegram if set):
  cycles, PnL after fees, depth reached, peak margin, peak capital (margin + open loss), and totals.

### Investor dashboard (read-only)
`dashboard.py` serves one private page at `https://3-106-111-8.sslip.io/paxg/<PAXG_DASH_TOKEN>`
(service `tppd-paxg-dash`, port 8097, Caddy `/paxg/*`). It opens `data/paxg.db` read-only and shows the live $8
strategy: totals (net profit after fees, cycles won/lost, win rate, fees, max steps, peak capital, drawdown,
return on peak capital), a profit curve, the win/loss sequence, steps per cycle, then day by day → cycle by
cycle → each fill. Times in IST; refreshes every minute; works on phone and laptop. It never shows the account
name, keys or order ids. Live cycles that started before `PAXG_DASH_SINCE` and the `PAXG_DASH_EXCLUDE` records
(the paper leftover `live8:1`) are left out. Paper strategies stay hidden unless `PAXG_DASH_PAPER=true`, and
then they carry a SIMULATED label.

```bash
~/deploy-paxg main && ~/deploy-paxg main     # twice the first time: run 1 updates the installer itself
sudo bash ~/paxg_bot/install_dashboard.sh    # token, service, Caddy route; prints the link
```
New link (revokes the old one): edit `PAXG_DASH_TOKEN` in `~/paxg_bot/.env`, then `sudo systemctl restart tppd-paxg-dash`.

**Emergency stop:** `sudo systemctl stop tppd-paxg`, then in the Delta app cancel the PAXGUSD orders and
close the short. If you only stop the service, the resting orders stay on the exchange.
