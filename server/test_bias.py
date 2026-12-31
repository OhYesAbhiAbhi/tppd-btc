"""Offline tests for the option-flow bias trader (no network, no keys)."""
import os
import csv
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

import bias_trader as bt
from condor import IST

WED = datetime(2026, 11, 11, 22, 31, tzinfo=IST).timestamp()
THU = datetime(2026, 11, 12, 22, 31, tzinfo=IST).timestamp()


class FakeFut:
    def __init__(self, px=72000.0):
        self.px, self.orders, self.cancels, self.held = px, [], [], 0

    def ticker(self, symbol):
        assert symbol == "BTCUSD"
        return {"mark_price": str(self.px)}

    def product(self, symbol):
        return {"id": 27}

    def candles(self, symbol, res, start, end):
        step = {"1m": 60, "15m": 900, "1h": 3600}[res]
        n = int((end - start) // step)
        return [{"time": start + i * step, "open": self.px, "high": self.px, "low": self.px, "close": self.px}
                for i in range(n)]

    def place_order(self, **o):
        self.orders.append(o)
        if o.get("stop_order_type"):
            return {"id": 900 + len(self.orders), "size": o["size"], "unfilled_size": o["size"]}
        self.held += (o["size"] if o["side"] == "buy" else -o["size"])
        return {"id": len(self.orders), "size": o["size"], "unfilled_size": 0, "average_fill_price": str(self.px)}

    def cancel_order(self, oid, pid):
        self.cancels.append(oid)

    def positions(self):
        return [{"product_id": 27, "size": self.held}] if self.held else []


class Base(unittest.TestCase):
    mode = "live"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = type("C", (bt.BiasConfig,), {"DATA_DIR": self.tmp, "MODE": self.mode, "TELEGRAM_BOT_TOKEN": "",
                                                "LOTS": 50, "CHECK_SECONDS": 0, "WIDE_MODE": "paper"})
        self.clock = [THU]
        self.fx = FakeFut()
        self.msgs = []
        self.b = self.make()

    def make(self):
        b = bt.BiasTrader(self.fx, self.cfg, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None)
        b.notify = lambda m: self.msgs.append(m)
        self.set(b)
        return b

    def set(self, b, ps=0.81, st=-1, crowd=3.1, taker=0.512, vols=(58, 65, 45), oi=0.0, rsi=40.0):
        self.r = dict(ps=ps, st=st, crowd=crowd, taker=taker, vols=vols, oi=oi, rsi=rsi)
        b.deribit_put_share = lambda: (self.r["ps"], 1800.0) if self.r["ps"] is not None else (_ for _ in ()).throw(OSError("down"))
        b.st_dir = lambda: self.r["st"]
        b.crowd = lambda: self.r["crowd"]
        b.taker_share = lambda: self.r["taker"]
        b.vols = lambda: self.r["vols"]
        b.oi_change_1h = lambda: self.r["oi"]
        b.rsi15 = lambda: self.r["rsi"]

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def rows(self):
        with open(f"{self.tmp}/trades.csv") as f:
            return list(csv.DictReader(f))

    def entry_orders(self):
        return [o for o in self.fx.orders if not o.get("stop_order_type") and not o.get("reduce_only")]


class TestEntry(Base):
    def test_thursday_short_goes_live_with_exchange_stop(self):
        self.b.step()
        pos = self.b.state["open"][0]
        self.assertEqual((pos["mode"], pos["side"], pos["lots"]), ("live", -1, 50))
        self.assertEqual(self.entry_orders()[0]["side"], "sell")
        stop = [o for o in self.fx.orders if o.get("stop_order_type")][0]
        self.assertEqual(stop["side"], "buy")
        self.assertTrue(stop["reduce_only"])
        self.assertGreater(float(stop["stop_price"]), 72000)
        self.assertIn("LIVE SHORT", self.msgs[-1])

    def test_thursday_crowd_fail_is_paper_only(self):
        self.r["crowd"] = 1.1
        self.b.step()
        self.assertEqual(self.b.state["open"][0]["mode"], "paper")
        self.assertEqual(self.fx.orders, [])

    def test_crowd_unreadable_is_paper_only(self):
        self.r["crowd"] = None
        self.b.step()
        self.assertEqual(self.b.state["open"][0]["mode"], "paper")
        self.assertEqual(self.fx.orders, [])

    def test_other_night_signal_is_paper_even_in_live_mode(self):
        self.clock[0] = WED
        self.b.step()
        self.assertEqual(self.b.state["open"][0]["mode"], "paper")
        self.assertEqual(self.fx.orders, [])

    def test_calm_other_night_left_to_strangle(self):
        self.clock[0] = WED
        self.r["vols"] = (20, 25, 35)
        self.b.step()
        self.assertEqual(self.b.state["open"], [])

    def test_calm_thursday_still_trades(self):
        self.r["vols"] = (20, 25, 35)
        self.b.step()
        self.assertEqual(self.b.state["open"][0]["mode"], "live")

    def test_no_signal_thursday_notice(self):
        self.r["ps"] = 0.60
        self.b.step()
        self.assertEqual(self.b.state["open"], [])
        self.assertIn("no bias trade", self.msgs[-1])

    def test_supertrend_must_agree(self):
        self.r["st"] = 1
        self.b.step()
        self.assertEqual(self.b.state["open"], [])

    def test_long_signal(self):
        self.r.update(ps=0.2, st=1, taker=0.49)
        self.b.step()
        pos = self.b.state["open"][0]
        self.assertEqual(pos["side"], 1)
        self.assertEqual(self.entry_orders()[0]["side"], "buy")

    def test_filters_recorded(self):
        self.r["taker"] = 0.53                                   # buyers 53%: against a short, so the move is not spent
        self.b.step()
        pos = self.b.state["open"][0]
        self.assertTrue(pos["not_spent"])
        self.assertAlmostEqual(pos["spot_flow"], -3.0, places=3)

    def test_once_per_night(self):
        self.b.step()
        self.clock[0] += 120
        self.b.step()
        self.assertEqual(len(self.b.state["open"]), 1)
        self.assertEqual(len(self.entry_orders()), 1)

    def test_outside_window_nothing(self):
        self.clock[0] = datetime(2026, 11, 12, 21, 0, tzinfo=IST).timestamp()
        self.b.step()
        self.assertEqual(self.b.state["open"], [])

    def test_option_flow_down_no_trade(self):
        self.r["ps"] = None
        self.b.step()
        self.assertEqual(self.b.state["open"], [])

    def test_vol_scaled_levels(self):
        self.b.step()
        pos = self.b.state["open"][0]
        self.assertAlmostEqual(pos["tp_pct"] / pos["sl_pct"], 2.0, places=2)
        self.assertGreater(pos["sl_pct"], 0.3)


class TestForce(Base):
    def request(self, side, age=0):
        import json as _j
        with open(f"{self.tmp}/force.json", "w") as f:
            _j.dump({"side": side, "ts": self.clock[0] - age}, f)

    def test_forced_long_goes_live_on_any_night_without_signal_or_crowd(self):
        self.clock[0] = WED + 3 * 3600                     # outside the 22:30 window, not Thursday
        self.r.update(ps=0.5, st=-1, crowd=1.0)
        self.request("long")
        self.b.step()
        pos = self.b.state["open"][0]
        self.assertEqual((pos["mode"], pos["side"]), ("live", 1))
        self.assertEqual(self.entry_orders()[0]["side"], "buy")
        stop = [o for o in self.fx.orders if o.get("stop_order_type")][0]
        self.assertEqual(stop["side"], "sell")
        self.assertTrue(stop["reduce_only"])
        self.assertGreater(pos["tp_pct"], 0)
        self.assertIn("FORCED (deviation) LIVE LONG", self.msgs[-1])
        self.assertFalse(os.path.exists(f"{self.tmp}/force.json"))

    def test_forced_only_once(self):
        self.clock[0] = WED + 3 * 3600
        self.request("long")
        self.b.step(); self.b.step()
        self.assertEqual(len(self.entry_orders()), 1)

    def test_forced_skipped_when_live_already_open(self):
        self.b.step()                                      # Thursday live short opens normally
        self.request("long")
        self.b.step()
        self.assertEqual(len(self.entry_orders()), 1)
        self.assertIn("already open", self.msgs[-1])

    def test_stale_request_ignored(self):
        self.clock[0] = WED + 3 * 3600
        self.request("long", age=3600)
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("ignored", self.msgs[-1])

    def test_paper_mode_never_trades_even_forced(self):
        self.cfg.MODE = "paper"
        self.clock[0] = WED + 3 * 3600
        self.request("long")
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertEqual(self.b.state["open"][0]["mode"], "paper")


class TestExit(Base):
    def open_short(self):
        self.b.step()
        return self.b.state["open"][0]

    def test_target(self):
        pos = self.open_short()
        self.fx.px = 72000 * (1 - pos["tp_pct"] / 100 - 0.001)
        self.clock[0] += 600
        self.b.step()
        self.assertEqual(self.b.state["open"], [])
        row = self.rows()[0]
        self.assertEqual(row["reason"], "target")
        self.assertGreater(float(row["net_usd"]), 0)
        close = [o for o in self.fx.orders if o.get("reduce_only") and not o.get("stop_order_type")][0]
        self.assertEqual(close["side"], "buy")
        self.assertEqual(len(self.fx.cancels), 1)

    def test_stop(self):
        pos = self.open_short()
        self.fx.px = 72000 * (1 + pos["sl_pct"] / 100 + 0.001)
        self.clock[0] += 600
        self.b.step()
        self.assertEqual(self.rows()[0]["reason"], "stop")
        self.assertLess(float(self.rows()[0]["net_usd"]), 0)

    def test_time_exit(self):
        self.open_short()
        self.clock[0] = datetime(2026, 11, 13, 17, 30, 5, tzinfo=IST).timestamp()
        self.b.step()
        self.assertEqual(self.rows()[0]["reason"], "time (17:30)")

    def test_rsi_return_exit(self):
        self.open_short()
        self.r["rsi"] = 22
        self.clock[0] += 900
        self.b.step()
        self.assertEqual(self.b.state["open"][0]["rsi_ext"], True)
        self.r["rsi"] = 33
        self.clock[0] += 900
        self.b.step()
        self.assertIn("RSI", self.rows()[0]["reason"])

    def test_oi_flush_exit(self):
        pos = self.open_short()
        self.r["oi"] = -2.0
        self.fx.px = 72000 * 0.991                               # 0.9% our way, below the target
        self.assertLess(0.9, pos["tp_pct"])
        orig = self.fx.candles
        self.fx.candles = lambda s, res, a, b: [{"close": 72000.0}] + orig(s, res, a, b)[1:]
        self.clock[0] += 900
        self.b.step()
        self.assertIn("OI flush", self.rows()[0]["reason"])

    def test_exchange_stop_already_filled(self):
        pos = self.open_short()
        self.fx.held = 0                                         # Delta's stop order closed it
        self.fx.px = 72000 * (1 + pos["sl_pct"] / 100 + 0.002)
        self.clock[0] += 600
        n = len(self.fx.orders)
        self.b.step()
        self.assertEqual(len(self.fx.orders), n)
        self.assertIn("already closed", self.rows()[0]["reason"])

    def test_restart_keeps_position(self):
        pos = self.open_short()
        b2 = self.make()
        self.fx.px = 72000 * (1 - pos["tp_pct"] / 100 - 0.001)
        self.clock[0] += 600
        b2.step()
        self.assertEqual(b2.state["open"], [])
        self.assertEqual(len(self.rows()), 1)


class TestDefaults(unittest.TestCase):
    def test_live_by_default_on_thursday_only(self):
        import os
        if not os.environ.get("BIAS_MODE"):
            self.assertEqual(bt.BiasConfig.MODE, "live")
        self.assertEqual(bt.BiasConfig.LIVE_DAYS, "Thu")


class TestPaperMode(Base):
    mode = "paper"

    def test_paper_mode_never_orders(self):
        self.b.step()
        self.assertEqual(self.b.state["open"][0]["mode"], "paper")
        pos = self.b.state["open"][0]
        self.fx.px = 72000 * (1 - pos["tp_pct"] / 100 - 0.001)
        self.clock[0] += 600
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertEqual(self.rows()[0]["mode"], "paper")


class Cand:
    def __init__(self, kind, strike, bid, ask, delta):
        self.kind, self.strike, self.bid, self.ask, self.delta, self.iv = kind, strike, bid, ask, delta, 0.5
        self.symbol = f"{'P' if kind == 'put' else 'C'}-BTC-{strike}-131126"


class TestWidePaper(Base):
    def setUp(self):
        super().setUp()
        self.clock[0] = WED
        self.r["ps"] = 0.5                                      # no bias signal: only the wide strangle
        self.quotes = {}
        self.b.wide_chain = lambda exp: [Cand("put", 69000, 30.0, 34.0, -0.09), Cand("put", 70000, 60.0, 66.0, -0.16),
                                         Cand("call", 75000, 28.0, 31.0, 0.10), Cand("call", 74000, 55.0, 60.0, 0.18)]
        self.b.opt_quote = lambda sym: self.quotes.get(sym, (30.0, 33.0))
        self.settle = None
        self.b.opt_settle = lambda sym: self.settle

    def wide_rows(self):
        with open(f"{self.tmp}/wide.csv") as f:
            return list(csv.DictReader(f))

    def test_opens_at_real_bids_on_skipped_night_no_orders(self):
        self.b.step()
        w = self.b.state["wide"][0]
        self.assertEqual((w["put"]["strike"], w["call"]["strike"]), (69000, 75000))
        self.assertAlmostEqual(w["credit"], 58.0)
        self.assertEqual(self.fx.orders, [])
        self.assertIn("PAPER wide strangle", self.msgs[-1])

    def test_not_on_calm_night(self):
        self.r["vols"] = (20, 25, 35)
        self.b.step()
        self.assertEqual(self.b.state["wide"], [])

    def test_not_on_thursday(self):
        self.clock[0] = THU
        self.b.step()
        self.assertEqual(self.b.state["wide"], [])

    def test_not_without_vol_readings(self):
        self.r["vols"] = (None, None, None)
        self.b.step()
        self.assertEqual(self.b.state["wide"], [])

    def test_stop_when_loss_reaches_premium(self):
        self.b.step()
        w = self.b.state["wide"][0]
        self.quotes = {w["put"]["symbol"]: (110.0, 118.0), w["call"]["symbol"]: (1.0, 2.0)}
        self.clock[0] += 300
        self.b.step()
        self.assertEqual(self.b.state["wide"], [])
        row = self.wide_rows()[0]
        self.assertIn("stop", row["reason"])
        self.assertLess(float(row["net_usd"]), -11)

    def test_held_and_settled_for_profit(self):
        self.b.step()
        self.quotes = {}                                          # quiet: asks stay low
        self.settle = 72000.0
        self.clock[0] = datetime(2026, 11, 12, 17, 41, tzinfo=IST).timestamp()
        self.b.step()
        row = self.wide_rows()[0]
        self.assertEqual(row["reason"], "expiry")
        self.assertGreater(float(row["net_usd"]), 10)

    def test_settled_in_the_money(self):
        self.b.step()
        self.settle = 76000.0                                     # call 75000 is 1,000 in the money
        self.clock[0] = datetime(2026, 11, 12, 17, 41, tzinfo=IST).timestamp()
        self.b.step()
        self.assertLess(float(self.wide_rows()[0]["net_usd"]), -150)

    def test_once_per_night_and_survives_restart(self):
        self.b.step()
        self.clock[0] += 120
        self.b.step()
        self.assertEqual(len(self.b.state["wide"]), 1)
        b2 = self.make()
        b2.wide_chain, b2.opt_quote, b2.opt_settle = self.b.wide_chain, self.b.opt_quote, self.b.opt_settle
        self.settle = 72000.0
        self.clock[0] = datetime(2026, 11, 12, 17, 41, tzinfo=IST).timestamp()
        b2.step()
        self.assertEqual(len(self.wide_rows()), 1)

    def test_off_switch(self):
        self.cfg.WIDE = False
        self.b.step()
        self.assertEqual(self.b.state["wide"], [])


class TestWideLive(unittest.TestCase):
    """Live wide strangle against the options fake used by the strangle tests."""
    def setUp(self):
        from test_condor import FakeDelta
        self.tmp = tempfile.mkdtemp()
        self.cfg = type("C", (bt.BiasConfig,), {"DATA_DIR": self.tmp, "MODE": "live", "TELEGRAM_BOT_TOKEN": "",
                                                "CHECK_SECONDS": 0, "WIDE_MODE": "live", "API_KEY": "k",
                                                "WIDE_LOTS": 200, "WIDE_DELTA": 0.10, "WIDE_MAX_RV1": 60.0,
                                                "WIDE_LEG_TP": 1.5})
        self.clock = [datetime(2026, 10, 21, 22, 31, tzinfo=IST).timestamp()]      # Wednesday night
        self.fx = FakeDelta(sfx="221026")
        self.fx.used = 0.1
        self.msgs = []
        self.b = self.make()

    def make(self):
        b = bt.BiasTrader(self.fx, self.cfg, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None)
        b.notify = lambda m: self.msgs.append(m)
        b.deribit_put_share = lambda: (0.5, 1800.0)                 # no bias signal
        b.st_dir, b.crowd, b.taker_share = (lambda: -1), (lambda: 1.0), (lambda: 0.5)
        b.vols, b.oi_change_1h, b.rsi15 = (lambda: (58, 65, 45)), (lambda: 0.0), (lambda: 50.0)
        b.opt_settle = lambda sym: self.fx.settlement
        return b

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def live_rows(self):
        with open(f"{self.tmp}/wide_live.csv") as f:
            return list(csv.DictReader(f))

    def held(self):
        return {p["product_symbol"]: p["size"] for p in self.fx.positions()}

    def test_sells_same_legs_live_and_keeps_paper(self):
        self.b.step()
        paper = self.b.state["wide"][0]
        lv = self.b.state["wide_live"]
        self.assertIsNotNone(lv)
        self.assertEqual(lv["legs"]["put"]["symbol"], paper["put"]["symbol"])
        self.assertEqual(lv["legs"]["call"]["symbol"], paper["call"]["symbol"])
        self.assertEqual(self.held(), {paper["put"]["symbol"]: -200, paper["call"]["symbol"]: -200})
        self.assertTrue(all(o["side"] == "sell" for o in self.fx.orders))
        self.assertIn("LIVE wide strangle x200", self.msgs[-1])

    def test_paper_mode_sends_no_orders(self):
        self.cfg.WIDE_MODE = "paper"
        self.b.step()
        self.assertEqual(len(self.b.state["wide"]), 1)
        self.assertIsNone(self.b.state["wide_live"])
        self.assertEqual(self.fx.orders, [])

    def test_entry_vol_rule_skips_live_keeps_paper(self):
        self.b.vols = lambda: (75, 65, 45)                       # last hour 75% > 60%
        self.b.step()
        self.assertEqual(len(self.b.state["wide"]), 1)            # paper still recorded
        self.assertIsNone(self.b.state["wide_live"])
        self.assertEqual(self.fx.orders, [])
        self.assertIn("last-hour vol 75% is above 60%", self.msgs[-1])

    def test_entry_vol_rule_at_limit_sells(self):
        self.b.vols = lambda: (60, 65, 45)                       # exactly 60% is allowed
        self.b.step()
        self.assertIsNotNone(self.b.state["wide_live"])

    def test_entry_vol_unavailable_skips(self):
        p = type("L", (), {"strike": 80000.0, "symbol": "P-BTC-80000-221026"})()
        c = type("L", (), {"strike": 95000.0, "symbol": "C-BTC-95000-221026"})()
        self.b.wide_live_open(p, c, None, 88000, v1=None)
        self.assertEqual(self.fx.orders, [])
        self.assertIn("last-hour vol unavailable", self.msgs[-1])

    def test_entry_vol_rule_off_with_zero(self):
        self.cfg.WIDE_MAX_RV1 = 0
        self.b.vols = lambda: (90, 65, 45)
        self.b.step()
        self.assertIsNotNone(self.b.state["wide_live"])

    def test_no_key_no_orders(self):
        self.cfg.API_KEY = ""
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("no Delta API key", self.msgs[-1])

    def test_clash_with_held_symbol_skips(self):
        self.b.step()                                              # learn tonight's legs, then reset
        sym = self.b.state["wide_live"]["legs"]["put"]["symbol"]
        self.tearDown(); self.setUp()
        self.fx.pos[sym] = -200                                    # e.g. the live strangle is short it
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertEqual(self.fx.pos[sym], -200)
        self.assertIn("already holds", self.msgs[-1])

    def test_margin_too_high_skips(self):
        self.fx.used = 0.6
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("margin in use 60%", self.msgs[-1])

    def test_one_leg_unfilled_buys_other_back(self):
        self.b.step()
        call = self.b.state["wide_live"]["legs"]["call"]["symbol"]
        self.tearDown(); self.setUp()
        self.fx.never_fill.add(call)
        self.b.step()
        self.assertIsNone(self.b.state["wide_live"])
        self.assertEqual(self.fx.positions(), [])
        self.assertIn("NOT opened", self.msgs[-1])

    def test_not_on_calm_night(self):
        self.b.vols = lambda: (20, 25, 35)
        self.b.step()
        self.assertEqual(self.fx.orders, [])

    def test_stop_needs_two_readings_then_buys_back(self):
        self.b.step()
        lv = self.b.state["wide_live"]
        c = self.fx._c(lv["legs"]["call"]["symbol"])
        c["quotes"]["best_ask"] = str(round((lv["credit"] * 2.5), 1))  # loss well past the premium
        n = len(self.fx.orders)
        self.clock[0] += 60
        self.b.step()
        self.assertIsNotNone(self.b.state["wide_live"])           # first reading: confirm only
        self.assertEqual(len(self.fx.orders), n)
        self.clock[0] += 30
        self.b.step()
        self.assertIsNone(self.b.state["wide_live"])
        self.assertEqual(self.fx.positions(), [])
        self.assertTrue(all(o.get("reduce_only") for o in self.fx.orders[n:]))
        r = self.live_rows()[0]
        self.assertTrue(r["note"].startswith("stopped at"))
        self.assertLess(float(r["net_usd"]), 0)

    def test_one_bad_reading_does_not_stop(self):
        self.b.step()
        lv = self.b.state["wide_live"]
        c = self.fx._c(lv["legs"]["call"]["symbol"])
        good = c["quotes"]["best_ask"]
        c["quotes"]["best_ask"] = "99999"
        self.clock[0] += 60
        self.b.step()
        c["quotes"]["best_ask"] = good
        self.clock[0] += 30
        self.b.step()
        self.assertIsNotNone(self.b.state["wide_live"])
        self.assertEqual(self.b.state["wide_live"]["below"], 0)

    def test_waits_for_delta_then_settles_for_full_premium(self):
        self.b.step()
        lv = self.b.state["wide_live"]
        self.clock[0] = datetime(2026, 10, 22, 17, 41, tzinfo=IST).timestamp()
        self.fx.settlement = 82000.0
        self.b.step()
        self.assertIsNotNone(self.b.state["wide_live"])           # Delta still shows the legs
        self.fx.pos.clear()
        self.clock[0] += 60
        self.b.step()
        self.assertIsNone(self.b.state["wide_live"])
        r = self.live_rows()[0]
        self.assertEqual(r["note"], "exchange settlement price")
        expect = (lv["credit"] - lv["fees_in"]) * 0.2
        self.assertAlmostEqual(float(r["net_usd"]), expect, places=3)

    def _ask(self, lv, k, v):
        self.fx._c(lv["legs"][k]["symbol"])["quotes"]["best_ask"] = str(v)

    def test_leg_take_profit_buys_back_one_leg_and_settles_the_other(self):
        self.b.step()
        lv = self.b.state["wide_live"]
        n = len(self.fx.orders)
        self._ask(lv, "put", 1.0)
        self.clock[0] += 60
        self.b.step()
        lv = self.b.state["wide_live"]
        self.assertIn("put", lv["closed"])
        new = self.fx.orders[n:]
        self.assertTrue(new and all(o.get("reduce_only") and o["side"] == "buy" for o in new))
        self.assertTrue(all(o["product_symbol"] == lv["legs"]["put"]["symbol"] for o in new if "product_symbol" in o))
        self.assertIn("bought back the put", self.msgs[-1])
        self.assertEqual(self.held().get(lv["legs"]["put"]["symbol"]), None)
        self.clock[0] += 60
        self.b.step()                                             # no second buy-back
        self.assertEqual(len(self.fx.orders), len(new) + n)
        self.clock[0] = datetime(2026, 10, 22, 17, 41, tzinfo=IST).timestamp()
        self.fx.settlement = 82000.0
        self.fx.pos.clear()
        self.b.step()
        r = self.live_rows()[0]
        self.assertIn("put bought back at", r["note"])
        paid = lv["closed"]["put"]
        expect = (lv["credit"] - paid - self.b.ofee(paid, lv["spot"]) - lv["fees_in"]) * 0.2
        self.assertAlmostEqual(float(r["net_usd"]), expect, places=3)

    def test_both_legs_cheap_closes_the_trade(self):
        self.b.step()
        lv = self.b.state["wide_live"]
        self._ask(lv, "put", 1.0)
        self._ask(lv, "call", 1.5)
        self.clock[0] += 60
        self.b.step()
        self.assertIsNone(self.b.state["wide_live"])
        self.assertEqual(self.fx.positions(), [])
        self.assertIn("both legs bought back early", self.live_rows()[0]["note"])

    def test_leg_take_profit_off(self):
        self.cfg.WIDE_LEG_TP = 0
        self.b.step()
        lv = self.b.state["wide_live"]
        n = len(self.fx.orders)
        self._ask(lv, "put", 0.5)
        self.clock[0] += 60
        self.b.step()
        self.assertEqual(len(self.fx.orders), n)
        self.assertFalse(self.b.state["wide_live"].get("closed"))

    def test_stop_after_leg_tp_only_closes_the_open_leg(self):
        self.b.step()
        lv = self.b.state["wide_live"]
        self._ask(lv, "put", 1.0)
        self.clock[0] += 60
        self.b.step()
        n = len(self.fx.orders)
        self._ask(lv, "call", round(lv["credit"] * 2.5, 1))
        for _ in range(2):
            self.clock[0] += 30
            self.b.step()
        self.assertIsNone(self.b.state["wide_live"])
        r = self.live_rows()[0]
        self.assertIn("put bought back earlier", r["note"])
        self.assertTrue(r["note"].startswith("stopped at"))
        self.assertEqual(self.fx.positions(), [])

    def test_restart_keeps_live_position(self):
        self.b.step()
        b2 = self.make()
        self.assertEqual(b2.state["wide_live"]["lots"], 200)


class TestHelpers(unittest.TestCase):
    def test_put_share_filters_near_dated_near_money(self):
        now = datetime(2026, 11, 12, 17, 0, tzinfo=timezone.utc).timestamp()
        tr = [{"instrument_name": "BTC-13NOV26-71000-P", "index_price": 71700, "amount": 3},
              {"instrument_name": "BTC-13NOV26-72000-C", "index_price": 71700, "amount": 1},
              {"instrument_name": "BTC-27NOV26-70000-P", "index_price": 71700, "amount": 50},   # too far out
              {"instrument_name": "BTC-13NOV26-60000-P", "index_price": 71700, "amount": 50}]   # too far OTM
        ps, vol = bt.put_share(tr, now)
        self.assertAlmostEqual(ps, 0.75)
        self.assertEqual(vol, 4)

    def test_supertrend_direction(self):
        up = [100 + i for i in range(60)]
        self.assertEqual(bt.supertrend([x + 1 for x in up], [x - 1 for x in up], up), 1)
        dn = [200 - i for i in range(60)]
        self.assertEqual(bt.supertrend([x + 1 for x in dn], [x - 1 for x in dn], dn), -1)

    def test_rsi_extremes(self):
        self.assertGreater(bt.rsi([100 + i for i in range(40)]), 90)
        self.assertLess(bt.rsi([200 - i for i in range(40)]), 10)


if __name__ == "__main__":
    unittest.main()
