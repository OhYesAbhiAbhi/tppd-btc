"""Offline tests for the Thursday paper tracker (no network, no keys, no orders)."""
import csv
import shutil
import tempfile
import unittest
from datetime import datetime

from condor import IST
from test_condor import FakeDelta
from condor import DeltaAPIError
from thursday_paper import ThursdayConfig, ThursdayPaper

THU = datetime(2026, 10, 22, 21, 40, tzinfo=IST).timestamp()      # Thursday, inside 21:30 + 60 min
EXPIRY = datetime(2026, 10, 23, 17, 30, tzinfo=IST).timestamp()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = type("T", (ThursdayConfig,), {"DATA_DIR": self.tmp, "TELEGRAM_BOT_TOKEN": "", "LOTS": 100,
                                                 "CHECK_SECONDS": 0, "LIVE_LOTS": 0})
        self.clock = [THU]
        self.fx = FakeDelta(sfx="231026")
        self.b = ThursdayPaper(self.fx, self.cfg, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def rows(self):
        with open(f"{self.tmp}/thursday.csv") as f:
            return list(csv.DictReader(f))

    def set_bid(self, sym, bid):
        c = next(c for c in self.fx.chain if c["symbol"] == sym)
        c["quotes"]["best_bid"] = str(bid)


class TestThursday(Base):
    def test_buys_three_on_thursday_no_orders(self):
        self.b.step()
        P = self.b.state["paper"]
        self.assertEqual(set(P), {"straddle_hold", "strangle30_hold", "straddle_2x"})
        self.assertEqual(self.fx.orders, [])
        a = P["straddle_hold"]["legs"]
        self.assertEqual(a["put"]["strike"], a["call"]["strike"])
        self.assertEqual(a["put"]["strike"], 82000)
        b = P["strangle30_hold"]["legs"]
        self.assertLess(b["put"]["strike"], 82000)
        self.assertGreater(b["call"]["strike"], 82000)
        self.assertEqual(P["straddle_hold"]["expiry"], "2026-10-23 17:30")

    def test_not_on_wednesday(self):
        self.clock[0] = datetime(2026, 10, 21, 21, 40, tzinfo=IST).timestamp()
        self.b.step()
        self.assertEqual(self.b.state["paper"], {})

    def test_once_per_thursday(self):
        self.b.step()
        self.clock[0] = EXPIRY + 11 * 60
        self.fx.settlement = 82000.0
        self.b.step()
        self.assertEqual(self.b.state["paper"], {})
        self.clock[0] = THU + 600                            # same Thursday again (e.g. restart)
        self.b.step()
        self.assertEqual(self.b.state["paper"], {})

    def test_2x_sells_only_strategy_c(self):
        self.b.step()
        sym = self.b.state["paper"]["straddle_2x"]["legs"]["call"]["symbol"]
        cost = self.b.state["paper"]["straddle_2x"]["cost"]
        self.clock[0] += 3600
        self.set_bid(sym, round(cost * 2.3, 1))               # call alone now worth >2x the straddle
        self.b.step()
        P = self.b.state["paper"]
        self.assertNotIn("straddle_2x", P)
        self.assertIn("straddle_hold", P)
        r = self.rows()
        self.assertEqual(r[0]["strategy"], "straddle_2x")
        self.assertGreater(float(r[0]["net_usd"]), 0)
        self.assertTrue(r[0]["note"].startswith("sold at"))

    def test_settles_hold_positions_at_exchange_price(self):
        self.b.step()
        self.clock[0] = EXPIRY + 11 * 60
        self.fx.settlement = 84000.0                          # up 2,000
        self.b.step()
        r = {x["strategy"]: x for x in self.rows()}
        self.assertEqual(len(r), 3)
        self.assertEqual(float(r["straddle_hold"]["settle_price"]), 84000.0)
        self.assertGreater(float(r["straddle_hold"]["net_usd"]), 0)         # 2,000 intrinsic beats cost
        self.assertEqual(float(r["straddle_hold"]["exit_value"]), 2000.0)

    def test_quiet_night_loses_premium(self):
        self.b.step()
        cost = {n: p["cost"] + p["fees_in"] for n, p in self.b.state["paper"].items()}
        self.clock[0] = EXPIRY + 11 * 60
        self.fx.settlement = 82000.0                          # pinned at the ATM strike
        self.b.step()
        r = {x["strategy"]: x for x in self.rows()}
        self.assertAlmostEqual(float(r["straddle_hold"]["net_usd"]), -cost["straddle_hold"] * 0.1, places=3)
        self.assertLess(float(r["strangle30_hold"]["net_usd"]), 0)

    def test_restart_keeps_positions(self):
        self.b.step()
        b2 = ThursdayPaper(self.fx, self.cfg, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None)
        self.assertEqual(set(b2.state["paper"]), {"straddle_hold", "strangle30_hold", "straddle_2x"})

    def test_restart_after_results_keeps_file_intact(self):
        self.b.step()
        self.clock[0] = EXPIRY + 11 * 60
        self.fx.settlement = 82000.0
        self.b.step()
        before = open(f"{self.tmp}/thursday.csv").read()
        ThursdayPaper(self.fx, self.cfg, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None)
        self.assertEqual(open(f"{self.tmp}/thursday.csv").read(), before)
        self.assertIn("Paper totals", self.b.summary_text())

    def test_best_multiple_tracked(self):
        self.b.step()
        sym = self.b.state["paper"]["straddle_hold"]["legs"]["put"]["symbol"]
        self.clock[0] += 600
        self.set_bid(sym, 1200.0)
        self.b.step()
        self.assertGreater(self.b.state["paper"]["straddle_hold"]["best"], 1.0)


class LiveBase(Base):
    def setUp(self):
        super().setUp()
        self.cfg.LIVE_LOTS, self.cfg.LIVE_KEY, self.cfg.LIVE_MAX_COST_USD = 100, "k", 150.0
        self.fx.used = 0.0
        self.msgs = []
        self.b.notify_live = lambda m: self.msgs.append(m)
        self.b.filter_readings = lambda: (55.0, 2.0)          # crash filter met unless a test says otherwise
        self.cfg.LIVE_NOON_EXIT, self.cfg.LIVE_NOON_HOUR = 0.7, 12

    def live_rows(self):
        with open(f"{self.tmp}/thursday_live.csv") as f:
            return list(csv.DictReader(f))


class TestThursdayLive(LiveBase):
    def test_buys_strategy_b_live_and_paper_still_recorded(self):
        self.b.step()
        lv = self.b.state["live"]
        self.assertIsNotNone(lv)
        self.assertEqual(set(self.b.state["paper"]), {"straddle_hold", "strangle30_hold", "straddle_2x"})
        paper_b = self.b.state["paper"]["strangle30_hold"]["legs"]
        self.assertEqual(lv["legs"]["put"]["symbol"], paper_b["put"]["symbol"])
        self.assertEqual(lv["legs"]["call"]["symbol"], paper_b["call"]["symbol"])
        held = {p["product_symbol"]: p["size"] for p in self.fx.positions()}
        self.assertEqual(held, {paper_b["put"]["symbol"]: 100, paper_b["call"]["symbol"]: 100})
        self.assertTrue(all(o["side"] == "buy" for o in self.fx.orders))
        self.assertEqual(lv["lots"], 100)
        self.assertIn("LIVE BUY x100", self.msgs[-1])

    def test_only_once_per_thursday(self):
        self.b.step()
        n = len(self.fx.orders)
        self.clock[0] += 120
        self.b.step()
        b2 = ThursdayPaper(self.fx, self.cfg, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None)
        b2.notify_live = lambda m: None
        b2.filter_readings = lambda: (55.0, 2.0)
        b2.step()                                            # restart: keeps the live position, no new orders
        self.assertEqual(len(self.fx.orders), n)
        self.assertIsNotNone(b2.state["live"])

    def test_off_when_live_lots_zero(self):
        self.cfg.LIVE_LOTS = 0
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIsNone(self.b.state["live"])

    def test_no_key_no_orders(self):
        self.cfg.LIVE_KEY = ""
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("no Delta API key", self.msgs[-1])
        self.assertEqual(len(self.b.state["paper"]), 3)

    def test_cost_cap(self):
        self.cfg.LIVE_MAX_COST_USD = 10.0
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("THU_LIVE_MAX_COST_USD", self.msgs[-1])

    def test_skips_when_account_holds_a_b_symbol(self):
        plan, _ = self.b.pick()
        sym = plan["picks"]["strangle30_hold"]["call"].symbol
        self.fx.pos[sym] = -200                              # e.g. the live strangle is short that call
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertEqual(self.fx.pos[sym], -200)
        self.assertIn("already holds", self.msgs[-1])

    def test_low_balance_skips(self):
        self.fx.used = 0.99
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("free balance", self.msgs[-1])

    def test_one_leg_unfilled_sells_the_other_back(self):
        plan, _ = self.b.pick()
        self.fx.never_fill.add(plan["picks"]["strangle30_hold"]["call"].symbol)
        self.b.step()
        self.assertIsNone(self.b.state["live"])
        self.assertEqual(self.fx.positions(), [])
        self.assertIn("NOT completed", self.msgs[-1])

    def test_waits_for_delta_then_records_live_result(self):
        self.b.step()
        lv = self.b.state["live"]
        self.clock[0] = EXPIRY + 11 * 60
        self.fx.settlement = 85000.0                         # up 3,000: the call finishes in the money
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])           # Delta still shows the legs
        self.fx.pos.clear()
        self.clock[0] += 60
        self.b.step()
        self.assertIsNone(self.b.state["live"])
        r = self.live_rows()[0]
        self.assertEqual(r["strategy"], "strangle30_live")
        call_k = lv["legs"]["call"]["strike"]
        self.assertAlmostEqual(float(r["exit_value"]), 85000.0 - call_k, places=1)
        expect = ((85000.0 - call_k) - lv["cost"] - lv["fees_in"]
                  - self.b.fee(85000.0 - call_k, lv["spot"])) * 0.1
        self.assertAlmostEqual(float(r["net_usd"]), expect, places=3)
        self.assertIn("live", r["note"])
        self.assertIn("SETTLED live B", self.msgs[-1])

    def _to_noon(self, minute=0):
        self.clock[0] = datetime(2026, 10, 23, 12, minute, tzinfo=IST).timestamp()

    def test_noon_sells_when_worth_little(self):
        self.b.step()
        lv = self.b.state["live"]
        for k in ("put", "call"):
            self.set_bid(lv["legs"][k]["symbol"], 50.0)
        self._to_noon()
        self.b.step()
        self.assertIsNone(self.b.state["live"])
        self.assertEqual(self.fx.positions(), [])
        sells = [o for o in self.fx.orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 2)
        self.assertTrue(all(o.get("reduce_only") for o in sells))
        r = self.live_rows()[0]
        self.assertIn("noon check", r["note"])
        self.assertLess(float(r["net_usd"]), 0)
        self.assertGreater(float(r["net_usd"]), -(lv["cost"] + lv["fees_in"]) * 0.1)
        self.assertIn("SOLD live B", self.msgs[-1])

    def test_noon_holds_when_worth_enough(self):
        self.b.step()
        lv = self.b.state["live"]
        for k in ("put", "call"):
            self.set_bid(lv["legs"][k]["symbol"], lv["cost"])          # worth ~2x what it cost
        self._to_noon()
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])
        self.assertFalse([o for o in self.fx.orders if o["side"] == "sell"])
        self.assertIn("Holding to 17:30", self.msgs[-1])
        for k in ("put", "call"):                                       # later drop doesn't trigger a second check
            self.set_bid(lv["legs"][k]["symbol"], 1.0)
        self.clock[0] += 3600
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])

    def test_noon_not_before_the_hour(self):
        self.b.step()
        lv = self.b.state["live"]
        for k in ("put", "call"):
            self.set_bid(lv["legs"][k]["symbol"], 1.0)
        self.clock[0] = datetime(2026, 10, 23, 11, 59, tzinfo=IST).timestamp()
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])
        self.assertFalse(self.b.state["live"].get("noon_done"))

    def test_noon_exit_off(self):
        self.cfg.LIVE_NOON_EXIT = 0
        self.b.step()
        lv = self.b.state["live"]
        for k in ("put", "call"):
            self.set_bid(lv["legs"][k]["symbol"], 1.0)
        self._to_noon()
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])

    def test_noon_sell_fails_keeps_holding(self):
        self.b.step()
        lv = self.b.state["live"]
        for k in ("put", "call"):
            self.set_bid(lv["legs"][k]["symbol"], 1.0)
        real = self.fx.place_order

        def no_fill(**o):
            if o["side"] == "sell":
                self.fx.orders.append(o)
                return {"id": 0, "size": o["size"], "unfilled_size": o["size"]}
            return real(**o)
        self.fx.place_order = no_fill
        self._to_noon()
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])
        self.assertIn("did not fill", self.msgs[-1])

    def test_quiet_night_loses_what_was_paid(self):
        self.b.step()
        lv = self.b.state["live"]
        self.clock[0] = EXPIRY + 11 * 60
        self.fx.settlement = 82000.0
        self.fx.pos.clear()
        self.b.step()
        r = self.live_rows()[0]
        self.assertAlmostEqual(float(r["net_usd"]), -(lv["cost"] + lv["fees_in"]) * 0.1, places=3)

    def test_api_error_on_account_check_skips(self):
        def boom():
            raise DeltaAPIError("invalid_api_key")
        self.fx.positions = boom
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("account check failed", self.msgs[-1])
        self.assertEqual(len(self.b.state["paper"]), 3)


class TestCrashFilter(LiveBase):
    def test_low_vol_no_live_buy(self):
        self.b.filter_readings = lambda: (35.0, 3.0)
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIsNone(self.b.state["live"])
        self.assertIn("crash filter not met", self.msgs[-1])
        self.assertEqual(len(self.b.state["paper"]), 3)         # paper still recorded

    def test_oi_falling_no_live_buy(self):
        self.b.filter_readings = lambda: (60.0, -0.8)
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("OI 24h -0.80%", self.msgs[-1])

    def test_oi_just_below_threshold(self):
        self.b.filter_readings = lambda: (60.0, 1.49)
        self.b.step()
        self.assertEqual(self.fx.orders, [])

    def test_both_met_buys(self):
        self.b.filter_readings = lambda: (45.0, 1.5)
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])
        self.assertIn("LIVE BUY", self.msgs[-1])

    def test_missing_reading_no_buy(self):
        self.b.filter_readings = lambda: (60.0, None)
        self.b.step()
        self.assertEqual(self.fx.orders, [])
        self.assertIn("unavailable", self.msgs[-1])

    def test_readings_logged_every_night(self):
        self.b.filter_readings = lambda: (35.0, 3.0)
        self.b.step()
        with open(f"{self.tmp}/thursday_filter.csv") as f:
            r = list(csv.DictReader(f))
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["rv24"], r[0]["oi24"], r[0]["buy"]), ("35.0", "3.0", "0"))

    def test_filter_can_be_opened_up(self):
        self.cfg.LIVE_MIN_RV24, self.cfg.LIVE_MIN_OI24 = 0.0, -100.0
        self.b.filter_readings = lambda: (10.0, -5.0)
        self.b.step()
        self.assertIsNotNone(self.b.state["live"])

    def test_oi_change_math(self):
        import thursday_paper as tp
        class R:
            def raise_for_status(self): pass
            def json(self): return [{"sumOpenInterest": "100000"}] + [{"sumOpenInterest": "101000"}] * 23 + [{"sumOpenInterest": "102000"}]
        orig = tp.requests.get
        tp.requests.get = lambda *a, **k: R()
        try:
            self.assertAlmostEqual(ThursdayPaper.oi_change_24h(self.b), 2.0)
        finally:
            tp.requests.get = orig


if __name__ == "__main__":
    unittest.main(verbosity=1)
