"""PAXG perpetual ladder bot for Delta Exchange India.

Runs three strategies on the same live PAXGUSD price:
  live8   - $8 fixed step, buy back $8 below the last sell (LIVE_MODE=live sends real orders)
  paper7  - $7 fixed step (paper, simulated fills)
  widen8  - $8 first step, each step 15% wider, buy back $6 below the average short (paper)

  python paxg_bot.py            run forever (systemd service tppd-paxg)
  python paxg_bot.py --status   print each strategy's current cycle, never trades
  python paxg_bot.py --report   daily summaries so far (+ data/trades_export.csv)
"""
import json
import logging
import signal
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

from config import Config
from delta_client import DeltaAPIError, DeltaClient
from exchange import LiveExchange, SimExchange
from heikin import HAFilter
from ladder import LadderEngine, Params
from store import IST, Store, format_summary, ist_day

log = logging.getLogger("paxg")


def setup_logging(data_dir):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(data_dir / "paxg.log", maxBytes=5_000_000, backupCount=5)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)


def make_notify(cfg):
    def notify(msg):
        log.info(msg)
        if cfg.TELEGRAM_BOT_TOKEN and cfg.TELEGRAM_CHAT_ID:
            try:
                requests.post(f"https://api.telegram.org/bot{cfg.TELEGRAM_BOT_TOKEN}/sendMessage",
                              json={"chat_id": cfg.TELEGRAM_CHAT_ID, "text": f"[paxg] {msg}"}, timeout=5)
            except requests.RequestException:
                pass
    return notify


def strategy_params(cfg):
    """(params, live?) for each enabled strategy."""
    common = dict(ladder=cfg.ladder(), lot_size=cfg.LOT_SIZE, leverage=cfg.LEVERAGE, maker_fee=cfg.MAKER_FEE,
                  taker_fee=cfg.TAKER_FEE, gst=cfg.GST, partial_close_seconds=cfg.PARTIAL_CLOSE_SECONDS,
                  retry_seconds=cfg.ORDER_RETRY_SECONDS, prefix=cfg.CLIENT_ID_PREFIX, use_filter=cfg.HA_FILTER,
                  min_edge=cfg.TARGET_MIN_EDGE)
    out = []
    if cfg.LIVE_MODE != "off":
        out.append((Params("live8", cfg.LIVE_STEP, cfg.LIVE_TARGET, **common), cfg.LIVE_MODE == "live"))
    if cfg.PAPER_FIXED7:
        out.append((Params("paper7", cfg.PAPER7_STEP, cfg.PAPER7_STEP, **common), False))
    if cfg.PAPER_WIDEN:
        out.append((Params("widen8", cfg.WIDEN_STEP, cfg.WIDEN_TARGET, scale=cfg.WIDEN_SCALE, target_mode="avg",
                           **common), False))
    return out


class Bot:
    def __init__(self, cfg, client=None, now=time.time):
        self.cfg = cfg
        self.now = now
        self.data = Path(cfg.DATA_DIR)
        self.data.mkdir(parents=True, exist_ok=True)
        self.c = client or DeltaClient(cfg.API_KEY, cfg.API_SECRET, cfg.DELTA_ENV)
        self.store = Store(self.data / "paxg.db")
        self.notify = make_notify(cfg)
        self.ha = HAFilter(self.c, cfg.SYMBOL, cfg.HA_RESOLUTION, cfg.HA_FILTER, now=now, log=log.info)
        tick = float((self.c.product(cfg.SYMBOL) or {}).get("tick_size") or 0.01)
        self.engines = []
        for p, live in strategy_params(cfg):
            saved = self._load(p.name)
            mode = "live" if live else "paper"
            if saved.get("mode", mode) != mode:           # LIVE_MODE changed: a paper cycle is not a real one
                log.info(f"{p.name}: mode changed to {mode}; starting fresh (old {saved.get('mode')} state dropped)")
                saved = {}
            if live:
                ex = LiveExchange(self.c, cfg.SYMBOL)
            else:
                ex = SimExchange(tick, saved.get("sim"))
            e = LadderEngine(p, ex, self.store, self.ha.allows_entry, saved.get("engine"), self.notify, log.info, now)
            self.engines.append(e)
        self.day = ist_day(now())

    def _state_path(self, name):
        return self.data / f"state_{name}.json"

    def _load(self, name):
        try:
            return json.loads(self._state_path(name).read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def save(self):
        for e in self.engines:
            d = {"engine": e.s, "mode": "live" if e.ex.live else "paper"}
            if not e.ex.live:
                e.ex.prune()
                d["sim"] = e.ex.dump()
            tmp = self._state_path(e.p.name).with_suffix(".tmp")
            tmp.write_text(json.dumps(d))
            tmp.replace(self._state_path(e.p.name))

    def price(self):
        t = self.c.ticker(self.cfg.SYMBOL)
        return float(t.get("close") or t.get("mark_price"))

    def step(self):
        price = self.price()
        for e in self.engines:
            try:
                if not e.ex.live:
                    e.ex.on_price(price)
                e.tick(price)
            except Exception as ex:                       # one strategy must never stop the others
                log.exception(f"{e.p.name}: unexpected error: {ex}")
        self.save()
        today = ist_day(self.now())
        if today != self.day:
            self.daily_summary(self.day)
            self.day = today

    def statuses(self):
        return [e.status() for e in self.engines]

    def daily_summary(self, day):
        rows = self.store.day_summary(day, self.statuses())
        if rows:
            self.store.write_summary_csv(self.data / "daily_summary.csv", rows)
        self.notify(format_summary(rows))

    def run(self):
        stop = {"flag": False}
        for e in self.engines:
            if e.ex.live:
                e.ex.set_leverage(self.cfg.LEVERAGE)
        signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
        acct = f" account={self.cfg.ACCOUNT_LABEL}" if self.cfg.ACCOUNT_LABEL else ""
        self.notify(f"started: env={self.cfg.DELTA_ENV}{acct} live8={self.cfg.LIVE_MODE} step=${self.cfg.LIVE_STEP} "
                    f"lev={self.cfg.LEVERAGE}x HA filter={'on' if self.cfg.HA_FILTER else 'off'} "
                    f"strategies={[e.p.name for e in self.engines]}")
        while not stop["flag"]:
            try:
                self.step()
            except DeltaAPIError as e:
                log.warning(f"price fetch failed: {e}")
            except Exception:
                log.exception("loop error")
            time.sleep(self.cfg.POLL_SECONDS)
        self.save()
        self.store.flush_peaks()
        log.info("stopped (orders stay on the exchange; a restart picks them up)")


def main():
    cfg = Config
    cfg.validate()
    data = Path(cfg.DATA_DIR)
    data.mkdir(parents=True, exist_ok=True)
    setup_logging(data)
    if "--report" in sys.argv:
        st = Store(data / "paxg.db")
        days = [r[0] for r in st.db.execute("SELECT DISTINCT day FROM trades UNION SELECT DISTINCT day FROM daily_peaks ORDER BY 1")]
        for d in days:
            print(format_summary(st.day_summary(d)))
        st.export_trades(data / "trades_export.csv")
        print(f"\nall trades: {data / 'trades_export.csv'}")
        return
    bot = Bot(cfg)
    if "--status" in sys.argv:
        price = bot.price()
        print(f"PAXGUSD {price}  ({datetime.now(IST):%d %b %H:%M IST})  account: {cfg.ACCOUNT_LABEL or '-'} "
              f"({cfg.DELTA_ENV}, live8 {cfg.LIVE_MODE})  HA filter: "
              f"{('entry allowed' if bot.ha.allows_entry() else 'waiting') if cfg.HA_FILTER else 'off'}")
        for e in bot.engines:
            print(json.dumps(e.status(price)))
        return
    bot.run()


if __name__ == "__main__":
    main()
