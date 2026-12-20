"""Offline tests for the PAXG ladder bot (no keys, no network).
Run:  cd paxg && python -m unittest -v test_paxg
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("BOT_ENV_FILE", "/nonexistent")

from config import Config                       # noqa: E402
from delta_client import DeltaAPIError          # noqa: E402
from exchange import LiveExchange, SimExchange  # noqa: E402
from heikin import HAFilter, heikin_ashi        # noqa: E402
from ladder import LadderEngine, Params        # noqa: E402
from store import Store, format_summary, ist_day  # noqa: E402

LADDER = Config.ladder()


class Clock:
    def __init__(self, t=1_800_000_000):
        self.t = t

    def __call__(self):
        return self.t


def engine(step=8.0, target=8.0, scale=1.0, mode="ref", ladder=LADDER, store=None, filt=None, clock=None,
           state=None, ex=None, price=2000.0):
    ex = ex or SimExchange(0.01)
    if ex.price is None:
        ex.on_price(price)
    clock = clock or Clock()
    p = Params("t", step, target, ladder, scale=scale, target_mode=mode, partial_close_seconds=120)
    return LadderEngine(p, ex, store, filt, state, now=clock), ex, clock


def move(e, ex, price):
    ex.on_price(price)
    e.tick(price)


class LadderTable(unittest.TestCase):
    def test_buy_to_close_sizes_match_the_strategy(self):
        p = Params("x", 8, 8, LADDER)
        self.assertEqual(p.cum, [1, 4, 11, 26, 58, 127, 274, 588, 1259, 2693, 5757, 12303, 26288])
        self.assertEqual(LADDER, [1, 3, 7, 15, 32, 69, 147, 314, 671, 1434, 3064, 6546, 13985])


class FixedStep(unittest.TestCase):
    def test_open_then_sell_then_target(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        s = e.s
        self.assertEqual((s["phase"], s["lots"], s["ref"]), ("active", 1, 2000.0))
        orders = {o["side"]: o for o in ex.open_orders()}
        self.assertEqual((orders["buy"]["size"], orders["buy"]["limit_price"]), (1, 1992.0))
        self.assertTrue(orders["buy"]["reduce_only"])
        self.assertEqual((orders["sell"]["size"], orders["sell"]["limit_price"]), (3, 2008.0))

        move(e, ex, 2008.0)                       # the sell fills -> step 1, new pair from 2008
        self.assertEqual((s["step"], s["lots"], s["ref"]), (1, 4, 2008.0))
        orders = {o["side"]: o for o in ex.open_orders()}
        self.assertEqual((orders["buy"]["size"], orders["buy"]["limit_price"]), (4, 2000.0))
        self.assertEqual((orders["sell"]["size"], orders["sell"]["limit_price"]), (7, 2016.0))

        move(e, ex, 2000.0)                       # buy fills -> cycle done, sell cancelled
        self.assertEqual(e.s["phase"], "idle")
        self.assertEqual(ex.position()["short"], 0)
        self.assertEqual(ex.open_orders(), [])

    def test_cycle_pnl_after_fees(self):
        st = Store(":memory:")
        e, ex, _ = engine(store=st)
        e.tick(2000.0)
        move(e, ex, 2008.0)
        move(e, ex, 2000.0)
        pnl, fees = st.db.execute("SELECT pnl, fees FROM cycles").fetchone()
        gross = (1 * 2000 + 3 * 2008 - 4 * 2000) * 0.001          # $0.024
        fee = (2000 + 3 * 2008 + 4 * 2000) * 0.001 * 0.0001 * 1.18
        self.assertAlmostEqual(fees, fee, places=6)
        self.assertAlmostEqual(pnl, gross - fee, places=6)
        self.assertEqual(st.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 3)

    def test_restarts_after_target(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        move(e, ex, 1992.0)
        self.assertEqual(e.s["phase"], "idle")
        e.tick(1992.0)                            # new cycle at market
        self.assertEqual((e.s["phase"], e.s["cycle"], e.s["ref"]), ("active", 2, 1992.0))

    def test_seven_dollar_paper(self):
        e, ex, _ = engine(step=7, target=7)
        e.tick(2000.0)
        levels = sorted(o["limit_price"] for o in ex.open_orders())
        self.assertEqual(levels, [1993.0, 2007.0])

    def test_last_step_only_buys(self):
        e, ex, _ = engine(ladder=[1, 3, 7])
        e.tick(2000.0)
        move(e, ex, 2008.0)
        move(e, ex, 2016.0)
        self.assertEqual((e.s["step"], e.s["lots"]), (2, 11))
        sides = [o["side"] for o in ex.open_orders()]
        self.assertEqual(sides, ["buy"])
        move(e, ex, 2100.0)                       # no stop loss: keeps waiting
        self.assertEqual((e.s["phase"], ex.position()["short"]), ("active", 11))
        move(e, ex, 2008.0)
        self.assertEqual(e.s["phase"], "idle")

    def test_gap_up_fills_sell_at_better_price_and_uses_it_as_ref(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        move(e, ex, 2011.5)                       # sell rests at 2008 -> sim fills at its limit
        self.assertEqual(e.s["ref"], 2008.0)

    def _jump_through_step_2(self, min_edge):
        """Cycle 303 in small: the step-2 sell is placed after the price has already jumped past its level."""
        st = Store(":memory:")
        e, ex, _ = engine(store=st)
        e.p.min_edge = min_edge
        e.tick(2000.0)                            # short 1 @2000, sell 3 rests @2008
        ex.on_price(2008.0)                       # sell 3 fills at its level
        ex.on_price(2030.0)                       # the price runs on before the bot looks
        e.tick(2030.0)                            # step 1: sell 7 @2016 is through the market -> fills @2030
        e.tick(2030.0)                            # step 2
        return e, ex, st

    def test_gap_fill_caps_buy_target_one_dollar_below_average(self):
        e, ex, st = self._jump_through_step_2(1.0)
        s = e.s
        self.assertEqual((s["step"], s["lots"], s["ref"]), (2, 11, 2030.0))
        orders = {o["side"]: o for o in ex.open_orders()}
        # fill - 8 = 2022 is above the 2021.27 average short; the cap puts the buy at avg - 1
        self.assertEqual((orders["buy"]["size"], orders["buy"]["limit_price"]), (11, 2020.27))
        self.assertEqual(orders["sell"]["limit_price"], 2038.0)      # next sell still $8 above the real fill
        move(e, ex, 2020.27)
        self.assertGreater(st.db.execute("SELECT pnl FROM cycles").fetchone()[0], 0)

    def test_no_cap_is_the_old_rule_and_can_lose(self):
        e, ex, st = self._jump_through_step_2(0)
        orders = {o["side"]: o for o in ex.open_orders()}
        self.assertEqual(orders["buy"]["limit_price"], 2022.0)
        move(e, ex, 2022.0)
        self.assertLess(st.db.execute("SELECT pnl FROM cycles").fetchone()[0], 0)

    def test_cap_does_not_move_normal_grid_targets(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        for k in range(1, 6):                     # walk up 5 steps on the plain $8 grid
            move(e, ex, 2000.0 + 8 * k)
            buy = [o for o in ex.open_orders() if o["side"] == "buy"][0]
            self.assertEqual(buy["limit_price"], 2000.0 + 8 * (k - 1))

    def test_paper_book_survives_restart(self):
        e, ex, clock = engine()
        e.tick(2000.0)
        move(e, ex, 2008.0)
        saved = {"engine": json.loads(json.dumps(e.s)), "sim": json.loads(json.dumps(ex.dump()))}
        ex2 = SimExchange(0.01, saved["sim"])
        e2, _, _ = engine(ex=ex2, state=saved["engine"], clock=clock)
        move(e2, ex2, 2016.0)
        self.assertEqual((e2.s["step"], e2.s["lots"]), (2, 11))


class Widening(unittest.TestCase):
    def test_steps_widen_and_target_is_below_average(self):
        e, ex, _ = engine(step=8, target=6, scale=1.15, mode="avg")
        e.tick(2000.0)
        o = {x["side"]: x for x in ex.open_orders()}
        self.assertEqual((o["buy"]["limit_price"], o["sell"]["limit_price"]), (1994.0, 2008.0))
        move(e, ex, 2008.0)
        avg = (2000 + 3 * 2008) / 4                # 2006
        o = {x["side"]: x for x in ex.open_orders()}
        self.assertAlmostEqual(o["buy"]["limit_price"], round(avg - 6, 2))
        self.assertAlmostEqual(o["sell"]["limit_price"], round(2008 + 8 * 1.15, 2))   # 2017.2
        move(e, ex, 2017.2)
        o = {x["side"]: x for x in ex.open_orders()}
        self.assertAlmostEqual(o["sell"]["limit_price"], round(2017.2 + 8 * 1.15 ** 2, 2))


class EntryFilter(unittest.TestCase):
    def test_filter_blocks_new_cycles(self):
        allow = {"v": False}
        e, ex, _ = engine(filt=lambda: allow["v"])
        e.tick(2000.0)
        self.assertEqual((e.s["phase"], ex.position()["short"]), ("idle", 0))
        allow["v"] = True
        e.tick(2000.0)
        self.assertEqual(e.s["phase"], "active")

    def test_filter_does_not_touch_an_open_cycle(self):
        allow = {"v": True}
        e, ex, _ = engine(filt=lambda: allow["v"])
        e.tick(2000.0)
        allow["v"] = False
        move(e, ex, 2008.0)
        self.assertEqual(e.s["step"], 1)

    def test_heikin_ashi_math_and_last_completed_candle(self):
        def c(t, o, h, l, cl):
            return {"time": t, "open": o, "high": h, "low": l, "close": cl}
        ha = heikin_ashi([c(0, 10, 12, 9, 11), c(900, 11, 13, 10, 12)])
        self.assertEqual(ha[0], (10.5, 10.5))
        self.assertEqual(ha[1], (10.5, 11.5))

        class FakeC:
            def __init__(self, rising):
                self.rising = rising
                self.calls = 0

            def candles(self, sym, res, start, end):
                self.calls += 1
                out, px = [], 2000.0
                for i in range(40):
                    t = start + i * 900
                    nxt = px + (2 if self.rising else -2)
                    out.append(c(t, px, max(px, nxt) + 0.5, min(px, nxt) - 0.5, nxt))
                    px = nxt
                # the still-forming candle (must be ignored): strongly the other way
                out.append(c(end, px, px + 50, px - 50, px - 40 if self.rising else px + 40))
                return out
        clock = Clock(1_800_000_000 - 1_800_000_000 % 900 + 100)
        self.assertFalse(HAFilter(FakeC(True), "PAXGUSD", now=clock).allows_entry())
        f = HAFilter(FakeC(False), "PAXGUSD", now=clock)
        self.assertTrue(f.allows_entry())
        f.allows_entry()
        self.assertEqual(f.c.calls, 1)            # cached within the candle
        self.assertTrue(HAFilter(FakeC(True), "PAXGUSD", enabled=False, now=clock).allows_entry())


class PartialFills(unittest.TestCase):
    def test_partial_sell_keeps_resting_until_complete(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        sell = [o for o in ex.open_orders() if o["side"] == "sell"][0]
        ex.partial_fill(sell["id"], 2)
        e.tick(2001.0)
        self.assertEqual((e.s["step"], e.s["lots"], e.s["sold_this_step"]), (0, 3, 2))
        move(e, ex, 2008.0)                       # the last lot fills -> step advances
        self.assertEqual((e.s["step"], e.s["lots"], e.s["sold_this_step"]), (1, 4, 0))
        buy = [o for o in ex.open_orders() if o["side"] == "buy"][0]
        self.assertEqual(buy["size"], 4)

    def test_partial_buy_cancels_sell_then_markets_rest_after_timeout(self):
        e, ex, clock = engine()
        e.tick(2000.0)
        move(e, ex, 2008.0)
        buy = [o for o in ex.open_orders() if o["side"] == "buy"][0]
        ex.price = 2000.0
        ex.partial_fill(buy["id"], 3)
        e.tick(2000.5)
        self.assertEqual(e.s["phase"], "closing")
        self.assertEqual([o["side"] for o in ex.open_orders()], ["buy"])   # sell cancelled
        clock.t += 60
        ex.price = 2001.0
        e.tick(2001.0)
        self.assertEqual(ex.position()["short"], 1)                      # still waiting
        clock.t += 61
        e.tick(2001.0)
        self.assertEqual((ex.position()["short"], e.s["phase"]), (0, "idle"))
        self.assertEqual(ex.open_orders(), [])

    def test_partial_buy_then_completes_on_its_own(self):
        e, ex, clock = engine()
        e.tick(2000.0)
        move(e, ex, 2008.0)
        buy = [o for o in ex.open_orders() if o["side"] == "buy"][0]
        ex.partial_fill(buy["id"], 1)
        e.tick(2000.0)
        move(e, ex, 2000.0)
        self.assertEqual((e.s["phase"], ex.position()["short"]), ("idle", 0))

    def test_part_filled_sell_left_over_after_target_is_bought_at_market(self):
        st = Store(":memory:")
        e, ex, _ = engine(store=st)
        e.tick(2000.0)
        move(e, ex, 2008.0)                       # step 1: short 4, sell 7 @2016 resting
        sell = [o for o in ex.open_orders() if o["side"] == "sell"][0]
        ex.price = 2016.0
        ex.partial_fill(sell["id"], 2)            # short 6 now, buy rests for 4
        e.tick(2016.0)
        move(e, ex, 2000.0)                       # buy 4 fills; 2 lots left short
        e.tick(2000.0)
        self.assertEqual((ex.position()["short"], e.s["phase"]), (0, "idle"))
        kinds = [r[0] for r in st.db.execute("SELECT kind FROM trades ORDER BY ts, rowid")]
        self.assertIn("cleanup", kinds)


class Recovery(unittest.TestCase):
    def test_fills_while_bot_was_down_are_picked_up(self):
        e, ex, clock = engine()
        e.tick(2000.0)
        state = json.loads(json.dumps(e.s))
        ex.on_price(2008.0)                       # sell fills while "down"
        e2, _, _ = engine(ex=ex, state=state, clock=clock)
        e2.tick(2008.0)
        self.assertEqual((e2.s["step"], e2.s["lots"], e2.s["ref"]), (1, 4, 2008.0))

    def test_order_cancelled_by_hand_is_placed_again(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        sell = [o for o in ex.open_orders() if o["side"] == "sell"][0]
        ex.cancel(sell["id"])
        e.tick(2001.0)
        sides = sorted(o["side"] for o in ex.open_orders())
        self.assertEqual(sides, ["buy", "sell"])

    def test_adopts_short_when_state_is_lost(self):
        e, ex, clock = engine()
        e.tick(2000.0)
        move(e, ex, 2008.0)                       # short 4, sell 7 @2016, buy 4 @2000
        e2, _, _ = engine(ex=ex, clock=clock)     # no saved state
        e2.tick(2009.0)
        s = e2.s
        self.assertEqual((s["phase"], s["step"], s["lots"], s["ref"]), ("active", 1, 4, 2008.0))
        o = sorted((x["side"], x["size"], x["limit_price"]) for x in ex.open_orders())
        self.assertEqual(o, [("buy", 4, 2000.0), ("sell", 7, 2016.0)])

    def test_closed_by_hand_ends_cycle(self):
        e, ex, _ = engine()
        e.tick(2000.0)
        ex.place("buy", 1, None, reduce_only=True)
        e.tick(2000.0)
        self.assertEqual(e.s["phase"], "idle")
        self.assertEqual(ex.open_orders(), [])

    def test_exchange_error_backs_off(self):
        e, ex, clock = engine()

        def boom(*a, **k):
            raise DeltaAPIError("insufficient margin")
        ex.place = boom
        e.tick(2000.0)
        self.assertGreater(e.s["retry_after"], clock.t)


class DuplicateOrders(unittest.TestCase):
    """live8 cycle 191 (7 Dec 2026): failed order reads left duplicate step sells resting."""

    def test_failed_read_backs_off_and_never_places_a_duplicate(self):
        e, ex, clock = engine()
        e.tick(2000.0)
        real = ex.order

        def flaky(oid):
            raise DeltaAPIError("network error on GET /v2/orders")
        ex.order = flaky
        e.tick(2001.0)
        e.tick(2001.0)
        self.assertGreater(e.s["retry_after"], clock.t)
        ex.order = real
        clock.t += 61
        e.tick(2001.0)
        sides = sorted(o["side"] for o in ex.open_orders())
        self.assertEqual(sides, ["buy", "sell"])

    def test_untracked_order_of_this_cycle_is_cancelled_and_its_fills_booked(self):
        st = Store(":memory:")
        notes = []
        e, ex, clock = engine(store=st)
        e.notify = notes.append
        e.tick(2000.0)
        stray = ex.place("sell", 3, 2008.0, client_id=e.cid("s"))   # e.g. a placement that timed out
        ex.partial_fill(stray["id"], 2)
        self.assertEqual(ex.position()["short"], 3)
        clock.t += 31
        e.tick(2001.0)
        self.assertEqual(ex.order(stray["id"])["state"], "cancelled")
        self.assertEqual(e.s["lots"], 3)
        kinds = [r[0] for r in st.db.execute("SELECT kind FROM trades WHERE order_id=?", (str(stray["id"]),))]
        self.assertEqual(kinds, ["untracked"])
        self.assertTrue(any("untracked sell" in n for n in notes))
        move(e, ex, 1992.0)                                          # target buys back all 3 -> no loss booked
        pnl = st.db.execute("SELECT pnl FROM cycles").fetchone()[0]
        self.assertGreater(pnl, 0)

    def test_position_mismatch_alerts_once(self):
        notes = []
        e, ex, _ = engine()
        e.notify = notes.append
        e.tick(2000.0)
        ex.place("sell", 2, None)                                    # a short opened by hand
        for _ in range(4):
            e.tick(2001.0)
        warn = [n for n in notes if "WARNING" in n]
        self.assertEqual(len(warn), 1)
        self.assertIn("short 3 lots but the bot counts 1", warn[0])


class Reconcile(unittest.TestCase):
    """Cycle 191 as it happened: three copies of the step-1 sell filled, the bot booked one."""

    def _db(self):
        st = Store(":memory:")
        T = 1_796_620_000
        st.trade("live8", 191, 0, "sell", 1, 3727.7, 0.0004, "100", "open", T)
        st.trade("live8", 191, 0, "sell", 3, 3735.7, 0.0013, "102", "add", T + 1680)
        st.trade("live8", 191, 1, "sell", 7, 3743.7, 0.0031, "104", "add", T + 2200)
        st.trade("live8", 191, 2, "buy", 11, 3735.7, 0.0048, "105", "target", T + 2580)
        st.trade("live8", 191, 2, "buy", 6, 3735.7, 0.0026, "106", "cleanup", T + 2589)
        st.cycle("live8", 191, T, T + 2590, 2, 11, -22.38, 0.0123, 0.4, 0.45, "target")
        st.cycle("paper7", 191, T, T + 2590, 0, 1, 0.01, 0.0, 0.0, 0.0, "target")
        return st.db, T

    @staticmethod
    def _fill(ts, side, size, px, oid, role="maker", fid=None):
        from datetime import datetime, timezone
        iso = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        return {"id": f"{oid}-{ts}" if fid is None else fid, "created_at": iso, "side": side, "size": size, "price": str(px),
                "order_id": int(oid), "role": role}

    def test_missed_duplicate_sells_are_found_and_pnl_corrected(self):
        import reconcile
        db, T = self._db()
        f = self._fill
        fills = [f(T, "sell", 1, 3727.7, 100, "taker"), f(T + 1680, "sell", 3, 3735.7, 101),
                 f(T + 1680, "sell", 3, 3735.7, 102), f(T + 1680, "sell", 3, 3735.7, 103),
                 f(T + 2200, "sell", 7, 3743.7, 104), f(T + 2580, "buy", 11, 3735.7, 105),
                 f(T + 2589, "buy", 6, 3735.7, 106, "taker"), f(T + 9999, "sell", 2, 3700.0, 999, "taker")]
        missing, outside = reconcile.plan(db, fills, T - 100)
        (key, rows), = missing.items()
        self.assertEqual(key[0], 191)
        self.assertEqual([(r[1], r[2], r[5]) for r in rows], [("sell", 3, "101"), ("sell", 3, "103")])
        self.assertEqual([(r[1], r[2]) for r in outside], [("sell", 2)])
        cash = sum(r[3] * r[2] * 0.001 for r in rows)
        self.assertAlmostEqual(-22.38 + cash, 0.034, places=2)      # the cycle really made ~ +3 cents

    def test_fills_pages_backwards_without_duplicates(self):
        from delta_client import DeltaClient
        f = self._fill
        allf = [f(1_796_600_000 + i, "sell", 1, 3700, 500 + i, fid=i) for i in range(5)]

        for newest_first in (True, False):
            class C(DeltaClient):
                def _request(self, method, path, params=None, body=None, auth=False):
                    from delta_client import iso_us
                    inside = [x for x in allf if params["start_time"] <= iso_us(x["created_at"]) <= params["end_time"]]
                    return sorted(inside, key=lambda x: x["created_at"], reverse=newest_first)[:params["page_size"]]
            got = C().fills(1, 1_796_000_000_000_000, 1_797_000_000_000_000, page_size=2)
            self.assertEqual([x["id"] for x in got], [0, 1, 2, 3, 4])


class FakeDelta:
    """Stands in for DeltaClient to test the live adapter's request shapes."""
    def __init__(self):
        self.placed = []
        self.lev = None
        self.polls = 0

    def product(self, sym):
        return {"id": 77, "tick_size": "0.1"}

    def set_leverage(self, pid, lev):
        self.lev = (pid, lev)

    def place_order(self, **body):
        self.placed.append(body)
        return {"id": 5, "size": body["size"], "unfilled_size": body["size"], "state": "open",
                "side": body["side"], "limit_price": body.get("limit_price"), "client_order_id": body["client_order_id"]}

    def get_order(self, oid):
        self.polls += 1
        return {"id": oid, "size": 1, "unfilled_size": 0, "state": "closed", "side": "sell",
                "average_fill_price": "4012.3", "limit_price": None}

    def position(self, pid):
        return {"size": -4, "entry_price": "4010.5"}


class LiveAdapter(unittest.TestCase):
    def test_orders_and_position(self):
        fd = FakeDelta()
        lx = LiveExchange(fd, "PAXGUSD", sleep=lambda s: None)
        lx.set_leverage(100)
        self.assertEqual(fd.lev, (77, 100))
        o = lx.place("sell", 1, None, client_id="pxl-x")
        self.assertEqual((o["avg_price"], o["filled"]), (4012.3, 1))
        self.assertEqual(fd.placed[0]["order_type"], "market_order")
        lx.place("buy", 4, 4004.04, reduce_only=True, client_id="pxl-y")
        b = fd.placed[1]
        self.assertEqual((b["limit_price"], b["reduce_only"], b["order_type"], b["product_id"]),
                         ("4004", "true", "limit_order", 77))
        self.assertEqual(lx.position(), {"short": 4, "long": 0, "entry_price": 4010.5})


class Reports(unittest.TestCase):
    def test_daily_summary_compares_strategies(self):
        st = Store(":memory:")
        clock = Clock()
        e1, x1, _ = engine(store=st, clock=clock)
        e1.p.name = "live8"
        e2, x2, _ = engine(step=7, target=7, store=st, clock=clock)
        e2.p.name = "paper7"
        for px in (2000.0, 2008.0, 2016.0, 2007.0, 2000.0):
            move(e1, x1, px)
            move(e2, x2, px)
        rows = {r["strategy"]: r for r in st.day_summary(ist_day(clock.t), [e1.status(), e2.status()])}
        self.assertEqual(rows["live8"]["cycles"], 1)
        self.assertEqual(rows["live8"]["max_depth"], 2)
        self.assertGreater(rows["live8"]["peak_margin"], 0)
        self.assertIn("paper7", rows)
        self.assertIn("live8:", format_summary(list(rows.values())))
        with tempfile.TemporaryDirectory() as d:
            st.write_summary_csv(Path(d) / "s.csv", list(rows.values()))
            st.export_trades(Path(d) / "t.csv")
            self.assertTrue((Path(d) / "t.csv").read_text().startswith("ts,"))


if __name__ == "__main__":
    unittest.main()


class FakeMarket:
    def __init__(self):
        self.px = 2000.0

    def product(self, sym):
        return {"id": 1, "tick_size": "0.01"}

    def ticker(self, sym):
        return {"close": str(self.px), "mark_price": str(self.px)}

    def candles(self, sym, res, start, end):
        out, px = [], 2100.0
        for i in range(30):                     # falling: HA not bullish -> entries allowed
            out.append({"time": start + i * 900, "open": px, "high": px + 1, "low": px - 3, "close": px - 2})
            px -= 2
        return out


class BotLoop(unittest.TestCase):
    def test_paper_run_end_to_end_with_restart_and_summary(self):
        import paxg_bot

        class Cfg(Config):
            pass
        with tempfile.TemporaryDirectory() as d:
            Cfg.DATA_DIR, Cfg.LIVE_MODE = d, "paper"
            clock = Clock()
            m = FakeMarket()
            bot = paxg_bot.Bot(Cfg, client=m, now=clock)
            self.assertEqual([e.p.name for e in bot.engines], ["live8", "paper7", "widen8"])
            for px in (2000.0, 2007.0, 2008.0, 2016.0):
                m.px = px
                bot.step()
            self.assertEqual([e.s["step"] for e in bot.engines], [2, 2, 1])  # widen8 next sell is 2017.20
            bot2 = paxg_bot.Bot(Cfg, client=m, now=clock)                   # restart from files
            self.assertEqual([e.s["step"] for e in bot2.engines], [2, 2, 1])
            m.px = 1990.0
            clock.t += 86400                                                # next IST day
            bot2.step()                                                     # all three hit target
            self.assertEqual([e.s["phase"] for e in bot2.engines], ["idle"] * 3)
            bot2.step()                                                     # and start again
            self.assertEqual([e.s["cycle"] for e in bot2.engines], [2, 2, 2])
            self.assertEqual(bot2.store.db.execute("SELECT COUNT(*) FROM cycles").fetchone()[0], 3)
            self.assertTrue((Path(d) / "daily_summary.csv").exists())


class Defaults(unittest.TestCase):
    def test_heikin_ashi_filter_is_off_by_default(self):
        self.assertFalse(Config.HA_FILTER)
        import paxg_bot
        self.assertTrue(all(not p.use_filter for p, _ in paxg_bot.strategy_params(Config)))


class ModeSwitch(unittest.TestCase):
    def test_live_mode_is_default_and_other_mode_cycle_is_dropped(self):
        self.assertEqual(Config.LIVE_MODE, "live")
        import paxg_bot

        class Cfg(Config):
            pass
        with tempfile.TemporaryDirectory() as d:
            Cfg.DATA_DIR, Cfg.LIVE_MODE = d, "paper"
            m, clock = FakeMarket(), Clock()
            bot = paxg_bot.Bot(Cfg, client=m, now=clock)
            bot.step()
            self.assertEqual(bot.engines[0].s["phase"], "active")
            st = json.loads((Path(d) / "state_live8.json").read_text())
            self.assertEqual(st["mode"], "paper")
            st["mode"] = "live"                       # pretend it was saved by the other mode
            (Path(d) / "state_live8.json").write_text(json.dumps(st))
            bot2 = paxg_bot.Bot(Cfg, client=m, now=clock)
            self.assertEqual(bot2.engines[0].s["phase"], "idle")      # dropped, starts fresh
            self.assertEqual(bot2.engines[1].s["phase"], "active")    # paper7 keeps its cycle


class Dashboard(unittest.TestCase):
    """The investor page: reads the DB read-only, hides paper leftovers and anything identifying."""

    def _settings(self, d, **kw):
        import dashboard
        os.environ.update({"PAXG_DASH_TOKEN": "t" * 24, "PAXG_DASH_SINCE": "2026-11-28 21:55",
                           "PAXG_DASH_EXCLUDE": "live8:1", "PAXG_DASH_PAPER": "false"})
        os.environ.update(kw)
        st = dashboard.Settings()
        st.data = Path(d)
        return dashboard, st

    def _db(self, d):
        s = Store(Path(d) / "paxg.db")
        live = dashboard_ts("2026-11-28 22:00")
        # paper leftover cycle 1 (started before go-live) and an explicitly excluded record
        s.trade("live8", 1, 0, "sell", 1, 3600.0, 0.0004, "sim-1", "add", live - 7200)
        s.cycle("live8", 1, live - 7200, live + 5, 0, 1, 3.64, 0.01, 0.04, 0.04, "closed outside the bot")
        # real cycles: a win at step 1, a loss at step 3, a win at step 2 on the next day
        s.trade("live8", 2, 0, "sell", 1, 3642.10, 0.0004, "ORDER-SECRET-1", "add", live + 60)
        s.trade("live8", 2, 0, "buy", 1, 3634.10, 0.0004, "ORDER-SECRET-2", "target", live + 600)
        s.cycle("live8", 2, live + 60, live + 600, 0, 1, 0.0072, 0.0008, 0.04, 0.04, "target")
        s.cycle("live8", 3, live + 700, live + 4000, 2, 11, -0.20, 0.09, 0.40, 0.55, "target")
        s.cycle("live8", 4, live + 90000, live + 91000, 1, 4, 0.05, 0.03, 0.15, 0.17, "target")
        s.cycle("paper7", 9, live + 100, live + 200, 0, 1, 0.006, 0.0008, 0.04, 0.04, "target")
        s.db.close()

    def test_totals_days_cycles_and_exclusions(self):
        with tempfile.TemporaryDirectory() as d:
            self._db(d)
            dashboard, st = self._settings(d)
            out = dashboard.payload(st)
            self.assertEqual(list(out["strategies"]), ["live8"])          # paper hidden by default
            s = out["strategies"]["live8"]
            self.assertFalse(s["simulated"])
            self.assertEqual([c["cycle"] for c in s["cycles"]], [2, 3, 4])   # bogus cycle 1 gone
            t = s["totals"]
            self.assertEqual((t["cycles"], t["wins"], t["losses"]), (3, 2, 1))
            self.assertEqual(t["max_steps"], 3)
            self.assertAlmostEqual(t["net"], 0.0072 - 0.20 + 0.05)
            self.assertAlmostEqual(t["fees"], 0.0008 + 0.09 + 0.03)
            self.assertAlmostEqual(t["max_drawdown"], -0.2)
            self.assertEqual(t["peak_capital"], 0.55)
            self.assertEqual(t["streak"], "1 win")
            self.assertEqual([x["day"] for x in s["days"]], ["2026-11-29", "2026-11-28"])
            self.assertEqual(s["days"][1]["cycles"], 2)
            self.assertEqual(s["cycles"][0]["start"], "28 Nov 2026, 22:01")          # IST
            self.assertEqual(len(s["cycles"][0]["fills"]), 2)
            self.assertEqual(s["cycles"][0]["fills"][1]["kind"], "Buy (target)")

    def test_page_has_no_identifying_data_and_needs_token(self):
        with tempfile.TemporaryDirectory() as d:
            self._db(d)
            dashboard, st = self._settings(d, ACCOUNT_LABEL="Mihir")
            html = dashboard.render(st)
            for secret in ("ORDER-SECRET", "Mihir", "sim-1", "API"):
                self.assertNotIn(secret, html)
            st.token = "t" * 24
            dashboard.Handler.st = st
            codes = []

            class H(dashboard.Handler):
                def __init__(self, path):
                    self.path = path

                def _send(self, code, body, ctype=""):
                    codes.append((code, body))
            for p in ("/paxg/" + "t" * 24, "/paxg/" + "t" * 24 + "/data.json", "/paxg/wrong", "/paxg/", "/"):
                H(p).do_GET()
            self.assertEqual([c for c, _ in codes], [200, 200, 404, 404, 404])
            self.assertIn('"live8"', codes[1][1])

    def test_paper_toggle_labels_simulated_and_open_cycle(self):
        with tempfile.TemporaryDirectory() as d:
            self._db(d)
            eng = {"phase": "active", "cycle": 5, "step": 1, "lots": 4, "cost": 4 * 3650.0, "cash": 4 * 3.65,
                   "fees": 0.003, "last_price": 3655.0, "cycle_start": dashboard_ts("2026-11-30 10:00"),
                   "peak_capital": 0.2}
            (Path(d) / "state_live8.json").write_text(json.dumps({"engine": eng, "mode": "live"}))
            dashboard, st = self._settings(d, PAXG_DASH_PAPER="true")
            out = dashboard.payload(st)
            self.assertEqual(list(out["strategies"]), ["live8", "paper7", "widen8"])
            self.assertTrue(out["strategies"]["paper7"]["simulated"])
            self.assertIn("Simulated", out["strategies"]["paper7"]["label"])
            o = out["strategies"]["live8"]["open"]
            self.assertEqual((o["steps"], o["short_lots"]), (2, 4))
            self.assertAlmostEqual(o["unrealized"], round(14.6 - 4 * 0.001 * 3655.0 - 0.003, 4))
            # a paper-mode state file is never shown as a live open cycle
            (Path(d) / "state_live8.json").write_text(json.dumps({"engine": eng, "mode": "paper"}))
            self.assertIsNone(dashboard.build(st, "live8")["open"])

    def test_empty_database(self):
        with tempfile.TemporaryDirectory() as d:
            dashboard, st = self._settings(d)
            s = dashboard.payload(st)["strategies"]["live8"]
            self.assertEqual((s["cycles"], s["totals"]["cycles"]), ([], 0))
            self.assertIn("<title>", dashboard.render(st))

    def tearDown(self):
        for k in ("PAXG_DASH_TOKEN", "PAXG_DASH_SINCE", "PAXG_DASH_EXCLUDE", "PAXG_DASH_PAPER", "ACCOUNT_LABEL"):
            os.environ.pop(k, None)


def dashboard_ts(s):
    import dashboard
    return dashboard.parse_ist(s)
