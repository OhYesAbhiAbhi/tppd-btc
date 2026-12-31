"""Thursday option-buying tracker: three PAPER strategies, plus strategy B bought LIVE (THU_LIVE_LOTS).

Every Thursday in the entry window (CONDOR_ENTRY_IST, default 21:30 IST, +60 min) it "buys" three
positions for Friday's 17:30 expiry at Delta's real ask prices, THU_LOTS lots each (default 100):
  A  straddle_hold   ATM put + ATM call (same strike nearest BTC), held to settlement
  B  strangle30_hold ~0.30-delta put + ~0.30-delta call, held to settlement
  C  straddle_2x     ATM straddle, sold at Delta's bids once both legs together are worth 2x what they
                     cost (fees included), otherwise held to settlement
Fees as the live bot (0.01% notional capped at 3.5% of premium, +18% GST). Results:
~/btc_bot/data_thursday/thursday.csv, Telegram tag [thursday-paper]. Based on
btc-thursday-long-options-2026-10-31 (backtest: hold versions made money in both halves but depend on a few
big nights; 2x exit was weak). Run alongside CONDOR_SKIP_DAYS=Thu on the live bot.

LIVE B (from 20 Dec 2026, after 7 paper Thursdays: A +$858, B +$821, C +$320; btc-paper-review-2026-12-20):
at the same moment as the paper buy, it also BUYS strategy B's two legs on Delta, THU_LIVE_LOTS each
(default 100; 0 = paper only), and holds them to settlement. No stop: the most it can lose is what it paid.
It skips the live buy (Telegram line, paper still recorded) when: no API key; B would cost more than
THU_LIVE_MAX_COST_USD (default $150); the account already holds either B symbol (e.g. the live strangle is
short that strike - buying it would net against the strangle); the wallet's free USD is under 1.2x the cost.
If only one leg fills, it sells that leg back. Results: data_thursday/thursday_live.csv (counted on the P&L
page as "Thu B 0.30 strangle (live)"), Telegram tag [thursday-live].

CRASH FILTER (from 20 Dec 2026, btc-live-b-oi-filter-2026-12-20): live B buys only when, at entry, BTC's 24 h
realised vol is above THU_LIVE_MIN_RV24 (40%) AND Binance BTCUSDT open interest rose at least THU_LIVE_MIN_OI24
(1.5%) over the last 24 h (new leveraged positions building in a volatile market). Backtest, Wednesday nights
Nov 2024 - Dec 2026, 100 lots: 21 buys, +$1,160, both years positive, worst stretch -$284 (every Wednesday:
-$2,427). If either reading is unavailable, no live buy. Every night's readings go to
data_thursday/thursday_filter.csv. Set THU_LIVE_MIN_RV24=0 and THU_LIVE_MIN_OI24=-100 to buy every week.

NOON EXIT (from 24 Dec 2026, btc-live-b-early-exit-2026-12-24): once, at THU_LIVE_NOON_HOUR (12:00 IST) on expiry
day, if live B's legs together fetch less than THU_LIVE_NOON_EXIT (0.7) x what B cost (bids after fees vs price
paid with fees), it sells both legs (reduce-only) and records the real result. Otherwise it holds to settlement.
Backtest, the 21 filtered Wednesdays: +$1,160 -> +$1,329, worst stretch -$284 -> -$223; every loser was worth
0.18-0.62x at noon, every winner >= 1.48x. A 06:00 check would have sold three of the biggest wins.
THU_LIVE_NOON_EXIT=0 turns it off.

    python thursday_paper.py            # run forever (service tppd-thursday)
    python thursday_paper.py --report   # paper results by strategy
    python thursday_paper.py --status   # what it is doing now
    python thursday_paper.py --once     # what it would buy right now (records nothing, no orders)
"""
import argparse
import csv
import json
from datetime import datetime
from pathlib import Path

import requests

import condor as cd
import strategy as st
from condor import (IST, Condor, CondorConfig, DeltaAPIError, DeltaClient, account_problem, intrinsic, log,
                    setup_logging)


def _env(name, default, cast=str):
    return cd._env(name, default, cast)


class ThursdayConfig(CondorConfig):
    MODE = "paper"                                    # never live, whatever .env says
    API_KEY = ""
    API_SECRET = ""
    DATA_DIR = _env("THU_DATA_DIR", str(Path(__file__).with_name("data_thursday")))
    LOTS = _env("THU_LOTS", 100, int)
    DAYS = _env("THU_DAYS", "Thu")                    # entry days (IST) to paper-trade
    TP_MULT = _env("THU_TP_MULT", 2.0, float)         # strategy C: sell at this multiple of cost
    WING_DELTA_TARGET = _env("THU_DELTA", 0.30, float)
    DELTA_TOL = _env("THU_DELTA_TOL", 0.08, float)
    MAX_SPREAD_PCT = _env("THU_MAX_SPREAD_PCT", 0.25, float)
    CHECK_SECONDS = _env("THU_CHECK_SECONDS", 30, int)
    LIVE_LOTS = _env("THU_LIVE_LOTS", 100, int)       # strategy B bought live with this many lots; 0 = paper only
    LIVE_MAX_COST_USD = _env("THU_LIVE_MAX_COST_USD", 150.0, float)  # skip the live buy if B costs more
    LIVE_KEY = CondorConfig.API_KEY                   # the owner's Delta key (paper parts never use it)
    LIVE_SECRET = CondorConfig.API_SECRET
    LIVE_SETTLE_MAX_H = 3                             # stop waiting for Delta to settle after this many hours
    LIVE_MIN_RV24 = _env("THU_LIVE_MIN_RV24", 40.0, float)   # live B only if BTC 24 h realised vol (%) is above this
    LIVE_MIN_OI24 = _env("THU_LIVE_MIN_OI24", 1.5, float)    # ... and Binance OI rose at least this % over 24 h
    LIVE_NOON_EXIT = _env("THU_LIVE_NOON_EXIT", 0.7, float)  # at LIVE_NOON_HOUR sell B if worth < this x what it cost; 0 = off
    LIVE_NOON_HOUR = _env("THU_LIVE_NOON_HOUR", 12, int)     # IST hour of that check, on expiry day
    BINANCE = _env("THU_BINANCE", "https://fapi.binance.com")


STRATS = {"straddle_hold": "A: ATM straddle, hold to 17:30",
          "strangle30_hold": "B: 0.30-delta strangle, hold to 17:30",
          "straddle_2x": "C: ATM straddle, sell at 2x cost"}
LIVE_NAME = "strangle30_live"
LIVE_LABEL = "B LIVE: 0.30-delta strangle, hold to 17:30"
COLS = ["strategy", "entry_ist", "expiry", "lots", "put", "call", "spot_entry", "cost", "fees_in",
        "exit_ist", "exit_value", "settle_price", "fees_out", "net_usd", "net_pct_cost", "note"]


class ThursdayPaper(Condor):
    def __init__(self, client, cfg=ThursdayConfig, **kw):
        super().__init__(client, cfg, **kw)
        self.state.setdefault("paper", {})
        self.state.setdefault("last_thu", None)
        self.state.setdefault("live", None)

    def notify(self, msg):
        log.info(msg)
        if self.cfg.TELEGRAM_BOT_TOKEN and self.cfg.TELEGRAM_CHAT_ID:
            try:
                requests.post(f"https://api.telegram.org/bot{self.cfg.TELEGRAM_BOT_TOKEN}/sendMessage",
                              json={"chat_id": self.cfg.TELEGRAM_CHAT_ID, "text": f"[thursday-paper] {msg}"},
                              timeout=5)
            except requests.RequestException:
                pass

    def notify_live(self, msg):
        log.info(msg)
        if self.cfg.TELEGRAM_BOT_TOKEN and self.cfg.TELEGRAM_CHAT_ID:
            try:
                requests.post(f"https://api.telegram.org/bot{self.cfg.TELEGRAM_BOT_TOKEN}/sendMessage",
                              json={"chat_id": self.cfg.TELEGRAM_CHAT_ID, "text": f"[thursday-live] {msg}"},
                              timeout=5)
            except requests.RequestException:
                pass

    def is_day(self):
        days = [d.strip()[:3].lower() for d in self.cfg.DAYS.split(",") if d.strip()]
        return self.ist().strftime("%a").lower() in days

    # ------------------------------------------------------------ selection
    def pick(self):
        """(dict strategy -> {put, call} option objects, expiry, spot) or (None, reason)."""
        cfg = self.cfg
        exp = self.next_expiry()
        chain = st.parse_chain(self.c.option_chain("BTC", exp.strftime("%d-%m-%Y")), exp.strftime("%d%m%y"))
        if not chain:
            return None, f"no options listed for {exp:%d %b} 17:30 expiry"
        spot = self.spot()
        ok = [c for c in chain if c.bid > 0 and c.ask > 0 and c.spread_pct <= cfg.MAX_SPREAD_PCT]
        strikes = sorted({c.strike for c in ok if c.kind == "put"} & {c.strike for c in ok if c.kind == "call"},
                         key=lambda k: abs(k - spot))
        if not strikes:
            return None, "no ATM strike with both a put and a call quoted"
        K = strikes[0]
        atm = {k: next(c for c in ok if c.kind == k and c.strike == K) for k in ("put", "call")}

        def wing(kind):
            otm = [c for c in ok if c.kind == kind and (c.strike < spot if kind == "put" else c.strike > spot)
                   and abs(abs(c.delta) - cfg.WING_DELTA_TARGET) <= cfg.DELTA_TOL]
            return min(otm, key=lambda c: abs(abs(c.delta) - cfg.WING_DELTA_TARGET)) if otm else None
        w = {k: wing(k) for k in ("put", "call")}
        picks = {"straddle_hold": atm, "straddle_2x": atm}
        if w["put"] and w["call"]:
            picks["strangle30_hold"] = w
        return {"picks": picks, "expiry": exp, "spot": spot}, "ok"

    # ---------------------------------------------------------------- entry
    def enter_all(self, plan):
        cfg, spot, exp = self.cfg, plan["spot"], plan["expiry"]
        cv = 0.001
        lines = []
        for name, legs in plan["picks"].items():
            cv = float(self.product(legs["put"].symbol).get("contract_value", 0.001))
            cost = legs["put"].ask + legs["call"].ask
            fees_in = self.fee(legs["put"].ask, spot) + self.fee(legs["call"].ask, spot)
            self.state["paper"][name] = {
                "strategy": name, "entry_ts": self.now(), "expiry": exp.strftime("%Y-%m-%d %H:%M"),
                "expiry_ts": exp.timestamp(), "lots": cfg.LOTS, "cv": cv, "spot": spot,
                "legs": {k: {"symbol": c.symbol, "strike": c.strike, "kind": k, "entry": c.ask}
                         for k, c in legs.items()},
                "cost": cost, "fees_in": fees_in, "tp": cfg.TP_MULT if name == "straddle_2x" else 0.0,
                "best": 0.0}
            usd = (cost + fees_in) * cv * cfg.LOTS
            lines.append(f"{STRATS[name][:1]}: {legs['put'].strike:.0f}P/{legs['call'].strike:.0f}C "
                         f"cost ${usd:.2f}")
        self.state["last_thu"] = self.ist().date().isoformat()   # saved before any live order: never buys twice
        self.save()
        self.notify(f"Paper BUY for {exp:%d %b} 17:30 expiry, BTC {spot:,.0f}, x{cfg.LOTS} each (no real "
                    f"orders): " + "; ".join(lines) + f". C sells at {cfg.TP_MULT:g}x; A and B hold to 17:30.")
        if cfg.LIVE_LOTS > 0:
            legs = plan["picks"].get("strangle30_hold")
            if not legs:
                self.notify_live(f"No live buy for {exp:%d %b}: no ~{cfg.WING_DELTA_TARGET:.2f}-delta put and call "
                                 f"quoted.")
                return
            ok, why = self.crash_filter()
            if not ok:
                self.notify_live(f"No live buy for {exp:%d %b}: {why}. Paper B still recorded.")
                return
            try:
                self.enter_live(legs, exp, spot)
            except Exception as e:                           # never let a live problem stop the paper tracker
                log.exception("live entry failed")
                self.notify_live(f"Live B buy FAILED ({e}). Check Delta for any open B legs.")

    # ----------------------------------------------------------------- live B
    def oi_change_24h(self):
        """% change of Binance BTCUSDT open interest over the last 24 h (hourly points)."""
        r = requests.get(f"{self.cfg.BINANCE}/futures/data/openInterestHist?symbol=BTCUSDT&period=1h&limit=25",
                         timeout=20, headers={"User-Agent": "tppd-thursday/1.0"})
        r.raise_for_status()
        pts = r.json()
        return (float(pts[-1]["sumOpenInterest"]) / float(pts[0]["sumOpenInterest"]) - 1) * 100

    def filter_readings(self):
        """(24 h realised vol %, 24 h OI change %); None for a reading that can't be fetched."""
        try:
            rv = self.realised_vol(1440)
        except Exception:
            rv = None
        try:
            oi = self.oi_change_24h()
        except Exception as e:
            log.warning(f"OI reading failed: {e}")
            oi = None
        return rv, oi

    def crash_filter(self):
        """(buy?, reason). Logs every night's readings to thursday_filter.csv."""
        cfg = self.cfg
        rv, oi = self.filter_readings()
        if rv is None or oi is None:
            ok, why = False, f"filter reading unavailable (24h vol {rv}, OI change {oi})"
        elif rv <= cfg.LIVE_MIN_RV24 or oi < cfg.LIVE_MIN_OI24:
            ok, why = False, (f"crash filter not met: 24h vol {rv:.0f}% (needs >{cfg.LIVE_MIN_RV24:g}%), OI 24h "
                              f"{oi:+.2f}% (needs >={cfg.LIVE_MIN_OI24:+g}%)")
        else:
            ok, why = True, f"crash filter met: 24h vol {rv:.0f}%, OI 24h {oi:+.2f}%"
        p = Path(cfg.DATA_DIR) / "thursday_filter.csv"
        new = not p.exists()
        with p.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["entry_ist", "rv24", "oi24", "buy", "reason"])
            w.writerow([self.ist().strftime("%Y-%m-%d %H:%M"), "" if rv is None else round(rv, 1),
                        "" if oi is None else round(oi, 3), int(ok), why])
        return ok, why

    def enter_live(self, legs, exp, spot):
        """Buy strategy B's put and call live, LIVE_LOTS each, and hold them to settlement."""
        cfg = self.cfg
        lots = cfg.LIVE_LOTS
        cv = float(self.product(legs["put"].symbol).get("contract_value", 0.001))
        est = (legs["put"].ask + legs["call"].ask + self.fee(legs["put"].ask, spot)
               + self.fee(legs["call"].ask, spot)) * cv * lots
        names = f"{legs['put'].strike:.0f}P/{legs['call'].strike:.0f}C"

        def skip(why):
            self.notify_live(f"No live buy for {exp:%d %b} ({names}, about ${est:.2f}): {why}. Paper B still recorded.")
        if not cfg.LIVE_KEY:
            return skip("no Delta API key on this server")
        if est > cfg.LIVE_MAX_COST_USD:
            return skip(f"cost above THU_LIVE_MAX_COST_USD ${cfg.LIVE_MAX_COST_USD:.0f}")
        try:
            held = {p.get("product_symbol") for p in (self.c.positions() or []) if float(p.get("size") or 0)}
            w = self.c.wallet() or []
        except DeltaAPIError as e:
            kind = account_problem(e)
            return skip(f"account check failed ({kind or e})")
        clash = [legs[k].symbol for k in ("put", "call") if legs[k].symbol in held]
        if clash:
            return skip(f"the account already holds {', '.join(clash)} (e.g. the live strangle); "
                        f"buying it would net against that position")
        usd = next((x for x in w if x.get("asset_symbol") == "USD"), None) or {}
        avail = st._f(usd.get("available_balance"))
        if avail < 1.2 * est:
            return skip(f"free balance ${avail:.2f} is under 1.2x the cost")

        fills = {}
        for k in ("put", "call"):
            px, got = self._work_order(legs[k], "buy", lots)
            fills[k] = (px, got)
            if got <= 0:
                break
        qty = min(fills.get(k, (0, 0))[1] for k in ("put", "call"))
        leg_d = {k: {"symbol": legs[k].symbol, "product_id": legs[k].product_id, "strike": legs[k].strike,
                     "kind": k, "entry": fills[k][0] if k in fills else 0.0} for k in ("put", "call")}
        for k, (px, got) in fills.items():                   # sell back anything beyond the matched quantity
            if got > qty:
                self._close(leg_d[k], "buy", got - qty)
        if qty <= 0:
            self.notify_live(f"Live B buy for {exp:%d %b} ({names}) NOT completed: a leg did not fill; anything "
                             f"filled was sold back. Paper B still recorded.")
            return
        cost = leg_d["put"]["entry"] + leg_d["call"]["entry"]
        fees_in = self.fee(leg_d["put"]["entry"], spot) + self.fee(leg_d["call"]["entry"], spot)
        self.state["live"] = {"strategy": LIVE_NAME, "entry_ts": self.now(), "expiry": exp.strftime("%Y-%m-%d %H:%M"),
                              "expiry_ts": exp.timestamp(), "lots": qty, "cv": cv, "spot": spot, "legs": leg_d,
                              "cost": cost, "fees_in": fees_in, "tp": 0.0, "best": 0.0}
        self.save()
        paid = (cost + fees_in) * cv * qty
        self.notify_live(f"LIVE BUY x{qty}: {names} for {exp:%d %b} 17:30, BTC {spot:,.0f}. Paid "
                         f"{leg_d['put']['entry']:g} + {leg_d['call']['entry']:g} = {cost:.1f}/BTC, ${paid:.2f} with "
                         f"fees. Held to settlement; the most it can lose is ${paid:.2f}.")

    def watch_live(self, pos):
        if self.now() - pos.get("checked", 0) < self.cfg.CHECK_SECONDS:
            return
        pos["checked"] = self.now()
        val, _ = self.value(pos)
        paid = pos["cost"] + pos["fees_in"]
        mult = val / paid if paid > 0 else 0
        if mult > pos.get("best", 0):
            pos["best"] = round(mult, 3)
            pos["best_ist"] = self.ist().strftime("%H:%M")
        self.save()
        self.noon_check(pos, mult)

    def noon_check(self, pos, mult):
        """Once, at LIVE_NOON_HOUR IST on expiry day: sell B if it is worth less than LIVE_NOON_EXIT x its cost."""
        cfg = self.cfg
        now = self.ist()
        if (cfg.LIVE_NOON_EXIT <= 0 or pos.get("noon_done") or now.hour < cfg.LIVE_NOON_HOUR
                or now.date() != datetime.fromtimestamp(pos["expiry_ts"], IST).date()):
            return
        pos["noon_done"] = True
        self.save()
        if mult >= cfg.LIVE_NOON_EXIT:
            self.notify_live(f"Noon check: live B worth {mult:.2f}x its cost (sell below {cfg.LIVE_NOON_EXIT:g}x). "
                             f"Holding to 17:30.")
            return
        exits, left = {}, 0
        for k, l in pos["legs"].items():
            px, got, rem = self._close(l, "buy", pos["lots"])
            exits[k] = px if got else 0.0
            left += rem
        if left >= 2 * pos["lots"]:
            self.notify_live(f"Noon check: live B worth {mult:.2f}x its cost, but the sell orders did not fill. "
                             f"Holding to settlement.")
            return
        units = pos["lots"] * pos["cv"]
        fees_out = sum(self.fee(x, pos["spot"]) for x in exits.values())
        net = (sum(exits.values()) - pos["cost"] - pos["fees_in"] - fees_out) * units
        note = (f"sold at noon check ({mult:.2f}x < {cfg.LIVE_NOON_EXIT:g}x); live"
                + (f"; {left} lots NOT sold" if left else ""))
        self.record(pos, exit_value=sum(exits.values()), settle="", fees_out=fees_out, net=net, note=note,
                    file="thursday_live.csv")
        self.state["live"] = None
        self.save()
        r = [float(x["net_usd"]) for x in self.rows("thursday_live.csv")]
        self.notify_live(f"SOLD live B x{pos['lots']} at the noon check ({pos['legs']['put']['strike']:.0f}P "
                         f"{exits['put']:g} / {pos['legs']['call']['strike']:.0f}C {exits['call']:g}): worth "
                         f"{mult:.2f}x its cost, below {cfg.LIVE_NOON_EXIT:g}x. Net {net:+.2f} USD"
                         + (f" ({left} lots NOT sold - check Delta)" if left else "")
                         + f". Live B total {sum(r):+.2f} USD over {len(r)} Thursdays.")

    def settle_live(self, pos):
        syms = {l["symbol"] for l in pos["legs"].values()}
        try:
            held = {p.get("product_symbol") for p in (self.c.positions() or []) if float(p.get("size") or 0)}
        except DeltaAPIError as e:
            self.note("live-settle", f"positions unavailable ({e}); will retry")
            return
        if held & syms and self.now() < pos["expiry_ts"] + self.cfg.LIVE_SETTLE_MAX_H * 3600:
            self.note("live-settle", "live B: expiry passed, Delta still shows the legs; waiting", every_s=600)
            return
        S, how = self.settle_price(pos)
        units = pos["lots"] * pos["cv"]
        vals = [intrinsic(l["kind"], l["strike"], S) for l in pos["legs"].values()]
        fees_out = sum(self.fee(v, pos["spot"]) for v in vals)
        net = (sum(vals) - pos["cost"] - pos["fees_in"] - fees_out) * units
        self.record(pos, exit_value=sum(vals), settle=S, fees_out=fees_out, net=net,
                    note=f"settled ({how}); live; best seen {pos.get('best', 0):.2f}x at {pos.get('best_ist', '-')}",
                    file="thursday_live.csv")
        self.state["live"] = None
        self.save()
        r = [float(x["net_usd"]) for x in self.rows("thursday_live.csv")]
        self.notify_live(f"SETTLED live B x{pos['lots']} ({pos['legs']['put']['strike']:.0f}P/"
                         f"{pos['legs']['call']['strike']:.0f}C): BTC {S:,.0f}. Net {net:+.2f} USD. Live B total "
                         f"{sum(r):+.2f} USD over {len(r)} Thursdays, {sum(v > 0 for v in r)} wins.")

    # ---------------------------------------------------------------- watch
    def value(self, pos):
        """What both legs fetch now at the bid, after exit fees (per BTC)."""
        bids = {}
        for k, l in pos["legs"].items():
            q = (self.c.ticker(l["symbol"]) or {}).get("quotes") or {}
            bids[k] = st._f(q.get("best_bid"))
        return sum(b - self.fee(b, pos["spot"]) for b in bids.values()), bids

    def watch(self, name, pos):
        if self.now() - pos.get("checked", 0) < self.cfg.CHECK_SECONDS:
            return
        pos["checked"] = self.now()
        val, bids = self.value(pos)
        paid = pos["cost"] + pos["fees_in"]
        mult = val / paid if paid > 0 else 0
        if mult > pos.get("best", 0):
            pos["best"] = round(mult, 3)
            pos["best_ist"] = self.ist().strftime("%H:%M")
            self.save()
        if pos["tp"] and val >= pos["tp"] * paid:
            units = pos["lots"] * pos["cv"]
            fees_out = sum(self.fee(b, pos["spot"]) for b in bids.values())
            net = (sum(bids.values()) - pos["cost"] - pos["fees_in"] - fees_out) * units
            self.record(pos, exit_value=sum(bids.values()), settle="", fees_out=fees_out, net=net,
                        note=f"sold at {mult:.2f}x at {self.ist():%H:%M}")
            del self.state["paper"][name]
            self.save()
            self.notify(f"{STRATS[name]}: SOLD at {mult:.2f}x cost at {self.ist():%H:%M}, BTC "
                        f"{self.spot():,.0f}. Net {net:+.2f} USD (paper). " + self.summary_text())

    # ----------------------------------------------------------- settlement
    def settle_price(self, pos):
        sym = pos["legs"]["put"]["symbol"]
        try:
            s = st._f(self.product(sym, fresh=True).get("settlement_price"))
        except DeltaAPIError:
            s = 0.0
        if s > 0.3 * pos["legs"]["put"]["strike"]:
            return s, "exchange settlement"
        return self.spot(), "spot at settlement (exchange price not available)"

    def settle_one(self, name, pos):
        S, how = self.settle_price(pos)
        units = pos["lots"] * pos["cv"]
        vals = [intrinsic(l["kind"], l["strike"], S) for l in pos["legs"].values()]
        fees_out = sum(self.fee(v, pos["spot"]) for v in vals)
        net = (sum(vals) - pos["cost"] - pos["fees_in"] - fees_out) * units
        best = pos.get("best", 0)
        self.record(pos, exit_value=sum(vals), settle=S, fees_out=fees_out, net=net,
                    note=f"settled ({how}); best seen {best:.2f}x at {pos.get('best_ist', '-')}")
        del self.state["paper"][name]
        self.save()
        return net, S

    def record(self, pos, exit_value, settle, fees_out, net, note, file="thursday.csv"):
        p = Path(self.cfg.DATA_DIR) / file
        new = not p.exists()
        units = pos["lots"] * pos["cv"]
        with p.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(COLS)
            w.writerow([pos["strategy"], datetime.fromtimestamp(pos["entry_ts"], IST).strftime("%Y-%m-%d %H:%M"),
                        pos["expiry"], pos["lots"], pos["legs"]["put"]["strike"], pos["legs"]["call"]["strike"],
                        round(pos["spot"], 1), round(pos["cost"], 2), round(pos["fees_in"], 4),
                        self.ist().strftime("%Y-%m-%d %H:%M"), round(exit_value, 2), settle and round(settle, 1),
                        round(fees_out, 4), round(net, 4),
                        round(net / ((pos["cost"] + pos["fees_in"]) * units), 4), note])

    def rows(self, file="thursday.csv"):
        p = Path(self.cfg.DATA_DIR) / file
        if not p.exists():
            return []
        with p.open() as f:
            return list(csv.DictReader(f))

    def summary_text(self):
        rows = self.rows()
        if not rows:
            return ""
        out = []
        for name in STRATS:
            r = [float(x["net_usd"]) for x in rows if x["strategy"] == name]
            if r:
                out.append(f"{STRATS[name][:1]} {sum(r):+.2f} ({len(r)} Thu, "
                           f"{sum(v > 0 for v in r)} wins)")
        return "Paper totals: " + ", ".join(out) + "."

    # ------------------------------------------------------------------ loop
    def step(self):
        live = self.state.get("live")
        if live:
            if self.now() >= live["expiry_ts"] + self.cfg.SETTLE_WAIT_MIN * 60:
                self.settle_live(live)
            elif self.now() < live["expiry_ts"]:
                self.watch_live(live)
        paper = self.state["paper"]
        for name, pos in list(paper.items()):
            if self.now() >= pos["expiry_ts"] + self.cfg.SETTLE_WAIT_MIN * 60:
                self.settle_one(name, pos)
                if not self.state["paper"]:
                    self.notify(f"SETTLED {pos['expiry']} (paper). " + self.report_lines(last=True)
                                + " " + self.summary_text())
            elif self.now() < pos["expiry_ts"]:
                self.watch(name, pos)
        if paper:
            return
        today = self.ist().date().isoformat()
        if not self.is_day() or not self.in_entry_window() or self.state.get("last_thu") == today:
            return
        plan, why = self.pick()
        if not plan:
            self.note("skip", f"no paper entry yet: {why}", every_s=600)
            return
        self.enter_all(plan)

    def report_lines(self, last=False):
        rows = self.rows()
        if last and rows:
            exp = rows[-1]["expiry"]
            rows = [r for r in rows if r["expiry"] == exp]
            return "This Thursday: " + "; ".join(f"{STRATS[r['strategy']][:1]} {float(r['net_usd']):+.2f}"
                                                 for r in rows) + "."
        return ""

    def run(self):
        self.notify(f"Thursday paper tracker started: every {self.cfg.DAYS} {self.cfg.ENTRY_IST} IST, "
                    f"x{self.cfg.LOTS} each — " + "; ".join(STRATS.values()) + ". " +
                    (f"Strategy B is also bought LIVE, x{self.cfg.LIVE_LOTS} (cap ${self.cfg.LIVE_MAX_COST_USD:.0f}), only when "
                     f"24h vol > {self.cfg.LIVE_MIN_RV24:g}% and Binance OI 24h >= {self.cfg.LIVE_MIN_OI24:+g}%."
                     if self.cfg.LIVE_LOTS > 0 else "Live B is off (THU_LIVE_LOTS=0)."))
        while True:
            try:
                self.step()
            except DeltaAPIError as e:
                log.warning(f"API error: {e}")
            except Exception:
                log.exception("unexpected error")
            self.sleep(10 if (self.state["paper"] or self.state.get("live")) else self.cfg.LOOP_SECONDS)

    def status(self):
        lv = self.state.get("live")
        live_line = ""
        if lv:
            val, _ = self.value(lv)
            paid = lv["cost"] + lv["fees_in"]
            live_line = (f"{LIVE_LABEL}: x{lv['lots']} {lv['legs']['put']['strike']:.0f}P/"
                         f"{lv['legs']['call']['strike']:.0f}C, worth {val / paid:.2f}x cost now, open P&L "
                         f"{(val - paid) * lv['lots'] * lv['cv']:+.2f} USD\n")
        if self.state["paper"]:
            out = []
            for name, pos in self.state["paper"].items():
                val, _ = self.value(pos)
                paid = pos["cost"] + pos["fees_in"]
                out.append(f"{STRATS[name]}: {pos['legs']['put']['strike']:.0f}P/{pos['legs']['call']['strike']:.0f}C, "
                           f"worth {val / paid:.2f}x cost now (best {pos.get('best', 0):.2f}x), open P&L "
                           f"{(val - paid) * pos['lots'] * pos['cv']:+.2f} USD")
            return live_line + "\n".join(out)
        return live_line + f"Idle: next paper buy on {self.cfg.DAYS} at {self.cfg.ENTRY_IST} IST. " + self.summary_text()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    cfg = ThursdayConfig
    setup_logging(cfg.DATA_DIR)
    live = cfg.LIVE_LOTS > 0 and cfg.LIVE_KEY
    bot = ThursdayPaper(DeltaClient(cfg.LIVE_KEY, cfg.LIVE_SECRET, cfg.DELTA_ENV) if live
                        else DeltaClient(env=cfg.DELTA_ENV), cfg)
    if a.report:
        rows = bot.rows()
        if not rows:
            print("No paper Thursdays yet.")
            return
        for name, lab in STRATS.items():
            r = [float(x["net_usd"]) for x in rows if x["strategy"] == name]
            if r:
                print(f"{lab:40} {len(r):3} Thursdays  total {sum(r):+8.2f} USD  wins {sum(v > 0 for v in r)}  "
                      f"best {max(r):+.2f}  worst {min(r):+.2f}")
        lr = [float(x["net_usd"]) for x in bot.rows("thursday_live.csv")]
        if lr:
            print(f"{LIVE_LABEL:40} {len(lr):3} Thursdays  total {sum(lr):+8.2f} USD  wins {sum(v > 0 for v in lr)}  "
                  f"best {max(lr):+.2f}  worst {min(lr):+.2f}")
        print()
        print((Path(cfg.DATA_DIR) / "thursday.csv").read_text())
        return
    if a.status:
        print(bot.status())
        return
    if a.once:
        plan, why = bot.pick()
        if not plan:
            print("Would not buy now:", why)
            return
        print(f"Expiry {plan['expiry']:%d %b %H:%M} IST, BTC {plan['spot']:,.0f}, x{cfg.LOTS} each")
        for name, legs in plan["picks"].items():
            cost = legs["put"].ask + legs["call"].ask
            print(f"  {STRATS[name]:40} {legs['put'].symbol} ask {legs['put'].ask} + {legs['call'].symbol} ask "
                  f"{legs['call'].ask} = {cost:.1f}/BTC (${cost * 0.001 * cfg.LOTS:.2f})")
        print(f"Today ({bot.ist():%A}) is {'a' if bot.is_day() else 'not a'} Thursday-tracker day.")
        rv, oi = bot.filter_readings()
        met = rv is not None and oi is not None and rv > cfg.LIVE_MIN_RV24 and oi >= cfg.LIVE_MIN_OI24
        print(f"Crash filter now: 24h vol {'n/a' if rv is None else f'{rv:.0f}%'} (needs >{cfg.LIVE_MIN_RV24:g}%), "
              f"Binance OI 24h {'n/a' if oi is None else f'{oi:+.2f}%'} (needs >={cfg.LIVE_MIN_OI24:+g}%) -> "
              f"{'WOULD BUY live B' if met else 'no live buy'}.")
        print(f"Live B: {'x' + str(cfg.LIVE_LOTS) if cfg.LIVE_LOTS > 0 else 'off'}, cost cap "
              f"${cfg.LIVE_MAX_COST_USD:.0f}, API key {'present' if cfg.LIVE_KEY else 'MISSING'}.")
        return
    bot.run()


if __name__ == "__main__":
    main()
