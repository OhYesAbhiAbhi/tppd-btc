"""The ladder (martingale) engine. One engine = one strategy on one exchange (live or simulated).

Cycle:
  1. Short ladder[0] lots at market. Its fill price is the reference ("ref").
  2. Rest a limit BUY for the whole short at the target and a limit SELL of the next step's lots
     at ref + gap(step).
       target = buy_ref - TARGET        (fixed strategies; buy_ref = the most recent sell's PLANNED level,
                                         its limit price. If a sell fills above its level because the price
                                         jumped through it, the target stays $TARGET below the level, not the
                                         fill: from the fill it could sit above the average short and close
                                         the cycle at a loss (live8 cycle 303, 10 Dec 2026). With
                                         target_from="fill" it is the old rule: the most recent sell fill.)
       next sell = ref + gap(step)      (ref = the most recent sell FILL, so the ladder never speeds up)
              = average short - TARGET  (widening strategy)
       gap(step) = STEP * SCALE**step   (SCALE = 1 for fixed steps)
  3. SELL fills -> cancel the buy, ref = that sell's fill price, step + 1, place the next pair.
     BUY fills  -> cancel the sell, the cycle is done, back to 1 (subject to the entry filter).
  At the last step only the buy rests. No stop loss, no time exit: it waits for the target.

Partial fills (the exchange is the source of truth, the engine reads order fills every tick):
  - SELL partly filled: the filled lots are added to the short at once; the order keeps resting
    for the rest. The step only advances once the whole step's lots are sold.
  - BUY partly filled: the cycle is ending. The sell is cancelled straight away and the buy keeps
    resting for PARTIAL_CLOSE_SECONDS; whatever is still short after that is bought at market
    (reduce-only). The same market clean-up runs if the buy completes but a part-filled sell
    left a few extra lots short.
  - An order that disappears without filling (cancelled by hand, expired) is placed again, but only once
    the exchange has confirmed it is no longer open. A failed read is an exchange error (back off and
    retry), never "the order is gone": treating it as gone left the old order resting next to a new one,
    and the duplicate's fills were never booked (live8 cycle 191, 7 Dec 2026).
  - Safety net: every SWEEP_SECONDS the engine cancels any order of its own for this cycle that it is not
    tracking and books what it filled, and it alerts if the exchange position differs from its own count.

Restart: the engine saves its state after every tick. On start it re-reads its orders by id and
the position, so fills that happened while it was down are picked up. If the state file is gone
but the account is short, it adopts the position: step = largest ladder step whose total fits,
ref = (resting sell price - gap) or (resting buy price + target) or the position's entry price.
"""
import time

from delta_client import DeltaAPIError


class Params:
    def __init__(self, name, step, target, ladder, scale=1.0, target_mode="ref", lot_size=0.001,
                 leverage=100, maker_fee=0.0001, taker_fee=0.0001, gst=0.18, partial_close_seconds=120,
                 retry_seconds=60, prefix="pxl", use_filter=True, sweep_seconds=30, target_from="planned"):
        self.name, self.step, self.target, self.ladder = name, step, target, list(ladder)
        self.scale, self.target_mode, self.lot_size, self.leverage = scale, target_mode, lot_size, leverage
        self.maker_fee, self.taker_fee, self.gst = maker_fee, taker_fee, gst
        self.partial_close_seconds, self.retry_seconds = partial_close_seconds, retry_seconds
        self.prefix, self.use_filter = prefix, use_filter
        self.sweep_seconds = sweep_seconds
        self.target_from = target_from
        self.cum = []
        t = 0
        for x in self.ladder:
            t += x
            self.cum.append(t)

    @property
    def last(self):
        return len(self.ladder) - 1


def fresh_state():
    return {"phase": "idle", "cycle": 0, "step": 0, "ref": None, "buy_ref": None, "lots": 0, "cost": 0.0,
            "sold_this_step": 0, "buy_oid": None, "sell_oid": None, "closing_since": None,
            "cycle_start": None, "cash": 0.0, "fees": 0.0, "recorded": {}, "peak_lots": 0,
            "peak_margin": 0.0, "peak_capital": 0.0, "retry_after": 0, "last_price": None,
            "last_sweep": 0, "mismatch": 0, "mismatch_alerted": False}


class LadderEngine:
    def __init__(self, params, ex, store=None, entry_filter=None, state=None, notify=None, log=None,
                 now=time.time):
        self.p = params
        self.ex = ex
        self.store = store
        self.entry_filter = entry_filter
        self.s = fresh_state()
        if state:
            self.s.update(state)
        self.notify = notify or (lambda m: None)
        self.log = log or (lambda m: None)
        self.now = now

    # ------------------------------------------------------------------ levels
    def gap(self, step):
        return self.p.step * (self.p.scale ** step)

    def avg_price(self):
        s = self.s
        return s["cost"] / s["lots"] if s["lots"] else s["ref"]

    def buy_level(self):
        if self.p.target_mode == "avg":
            base = self.avg_price()
        elif self.p.target_from == "planned" and self.s.get("buy_ref") is not None:
            base = min(self.s["buy_ref"], self.s["ref"])
        else:
            base = self.s["ref"]
        return base - self.p.target

    def sell_level(self):
        return self.s["ref"] + self.gap(self.s["step"])

    def cid(self, kind):
        return f"{self.p.prefix}-{self.p.name[:6]}-{self.s['cycle']}-{self.s['step']}-{kind}-{int(self.now()) % 100000}"

    def ours(self, o):
        return (o.get("client_id") or "").startswith(f"{self.p.prefix}-{self.p.name[:6]}-")

    # ------------------------------------------------------------------ main
    def tick(self, price):
        s = self.s
        s["last_price"] = price
        if self.now() < s["retry_after"]:
            return
        try:
            self._tick(price)
        except DeltaAPIError as e:
            self.s["retry_after"] = self.now() + self.p.retry_seconds
            self.notify(f"{self.p.name}: exchange error, retrying in {self.p.retry_seconds}s: {e}")
        self._track(price)

    def _tick(self, price):
        pos = self.ex.position()
        phase = self.s["phase"]
        if phase == "idle":
            if pos["long"]:
                self.log(f"{self.p.name}: account holds a LONG position; not starting cycles")
                return
            if pos["short"] > 0:
                self.adopt(pos)
                return
            self._cancel_strays()
            if self.p.use_filter and self.entry_filter and not self.entry_filter():
                return
            self.open_cycle()
        elif phase == "active":
            self._active(pos["short"])
        elif phase == "closing":
            self._closing(pos["short"])

    # --------------------------------------------------------------- phases
    def open_cycle(self):
        cycle = self.s["cycle"] + 1
        self.s["cycle"] = cycle                         # so the client order id names the new cycle
        o = self.ex.place("sell", self.p.ladder[0], None, client_id=self.cid("o"))
        if not o["filled"]:
            self.log(f"{self.p.name}: opening market order did not fill: {o}")
            if o["state"] == "open":
                self.ex.cancel(o["id"])
            return
        self.s = s = fresh_state()
        s["cycle"] = cycle
        s["cycle_start"] = self.now()
        s["phase"] = "active"
        self._record(o, kind="open")
        s["ref"] = s["buy_ref"] = o["avg_price"]
        self.notify(f"{self.p.name}: cycle {s['cycle']} opened, short {s['lots']} @ {s['ref']:.2f}")
        self._place_pair()

    def _place_pair(self):
        s = self.s
        s["buy_oid"] = s["sell_oid"] = None
        b = self.ex.place("buy", s["lots"], self.buy_level(), reduce_only=True, client_id=self.cid("b"))
        s["buy_oid"] = b["id"]
        self._record(b)
        if b["filled"]:
            return                                      # target already reached; next tick closes
        if s["step"] < self.p.last:
            self._place_sell()

    def _place_sell(self):
        s = self.s
        left = self.p.ladder[s["step"] + 1] - s["sold_this_step"]
        o = self.ex.place("sell", left, self.sell_level(), client_id=self.cid("s"))
        s["sell_oid"] = o["id"]
        self._record_sell(o)

    def _active(self, short):
        s = self.s
        self._sweep()
        if s["phase"] != "active":
            return
        buy, sell = self._get(s["buy_oid"]), self._get(s["sell_oid"])
        if buy:
            self._record(buy)
        if sell:
            self._record_sell(sell)
        self._check_position(short)
        # target reached (fully or partly), or the position was closed by hand
        if short == 0 or (buy and buy["filled"] > 0):
            if sell and sell["state"] == "open":
                self._record_sell(self.ex.cancel(sell["id"]))
            if self.ex.position()["short"] == 0:
                if buy and buy["state"] == "open":
                    self._record(self.ex.cancel(buy["id"]))
                self.finish("target" if buy and buy["filled"] > 0 else "closed outside the bot")
            else:
                s["phase"] = "closing"
                s["closing_since"] = self.now()
            return
        # the step's sell is complete: move up the ladder
        if s["step"] < self.p.last and s["sold_this_step"] >= self.p.ladder[s["step"] + 1]:
            if buy and buy["state"] == "open":
                buy = self.ex.cancel(buy["id"])
                self._record(buy)
                if buy["filled"] > 0:                   # it filled in the same instant
                    s["phase"] = "closing"
                    s["closing_since"] = self.now()
                    return
            s["step"] += 1
            s["sold_this_step"] = 0
            s["ref"] = sell["avg_price"] or sell["limit_price"]
            s["buy_ref"] = sell["limit_price"] or s["ref"]
            self.notify(f"{self.p.name}: cycle {s['cycle']} step {s['step']}: short {s['lots']} lots, "
                        f"last sell {s['ref']:.2f}, buy target {self.buy_level():.2f}")
            self._place_pair()
            return
        # keep both orders resting (re-place one that vanished without filling)
        if buy is None or buy["state"] != "open":
            b = self.ex.place("buy", s["lots"], self.buy_level(), reduce_only=True, client_id=self.cid("b"))
            s["buy_oid"] = b["id"]
            self._record(b)
            if b["filled"]:
                return
        if s["step"] < self.p.last and (sell is None or sell["state"] != "open"):
            self._place_sell()

    def _closing(self, short):
        s = self.s
        buy, sell = self._get(s["buy_oid"]), self._get(s["sell_oid"])
        if buy:
            self._record(buy)
        if sell:
            self._record_sell(self.ex.cancel(sell["id"]) if sell["state"] == "open" else sell)
        if short == 0:
            self.finish("target")
            return
        waited = self.now() - (s["closing_since"] or self.now())
        if buy and buy["state"] == "open" and waited < self.p.partial_close_seconds:
            return
        if buy and buy["state"] == "open":
            self._record(self.ex.cancel(buy["id"]))
        left = self.ex.position()["short"]
        if left > s["lots"]:
            self.notify(f"{self.p.name}: WARNING cycle {s['cycle']}: Delta shows short {left} lots but the bot "
                        f"counts {s['lots']}; buying all {left} back at market to finish the cycle")
        if left > 0:
            o = self.ex.place("buy", left, None, reduce_only=True, client_id=self.cid("c"))
            self._record(o, kind="cleanup")
            self.log(f"{self.p.name}: bought the last {left} lots at market to finish the cycle")
        if self.ex.position()["short"] == 0:
            self.finish("target")

    def finish(self, reason):
        s = self.s
        for oid in (s["buy_oid"], s["sell_oid"]):
            o = self._get(oid)
            if o and o["state"] == "open":
                self._record(self.ex.cancel(oid))
        pnl = s["cash"] - s["fees"]
        if self.store:
            self.store.cycle(self.p.name, s["cycle"], s["cycle_start"], self.now(), s["step"], s["peak_lots"],
                             pnl, s["fees"], s["peak_margin"], s["peak_capital"], reason)
        self.notify(f"{self.p.name}: cycle {s['cycle']} closed ({reason}) at depth {s['step']}, "
                    f"PnL ${pnl:.2f} after ${s['fees']:.2f} fees")
        keep = {k: s[k] for k in ("cycle",)}
        self.s = fresh_state()
        self.s.update(keep)

    def adopt(self, pos):
        """No saved cycle but the account is short: take it over (state file lost)."""
        s = self.s
        short, entry = pos["short"], pos["entry_price"]
        step = max([k for k, c in enumerate(self.p.cum) if c <= short] or [0])
        mine = [o for o in self.ex.open_orders() if self.ours(o)]
        sells = [o for o in mine if o["side"] == "sell" and o["limit_price"]]
        buys = [o for o in mine if o["side"] == "buy" and o["limit_price"]]
        if sells:
            ref = sells[0]["limit_price"] - self.gap(step)
        elif buys and self.p.target_mode == "ref":
            ref = buys[0]["limit_price"] + self.p.target
        else:
            ref = entry
        for o in mine:
            self.ex.cancel(o["id"])
        s["cycle"] += 1
        s.update({"phase": "active", "step": step, "ref": ref, "buy_ref": ref, "lots": short, "cost": entry * short,
                  "cash": entry * short * self.p.lot_size, "fees": 0.0, "recorded": {},
                  "sold_this_step": short - self.p.cum[step], "cycle_start": self.now(), "peak_lots": short})
        self.notify(f"{self.p.name}: adopted an existing short of {short} lots (avg {entry:.2f}) as step {step}, "
                    f"ref {ref:.2f}")
        self._place_pair()

    # -------------------------------------------------------------- helpers
    def _get(self, oid):
        """The order as the exchange has it now. A failed read raises (tick backs off and retries):
        it must never look like a vanished order, or a duplicate gets placed next to the live one."""
        if oid is None:
            return None
        return self.ex.order(oid)

    def _ours_this_cycle(self, o):
        return (o.get("client_id") or "").startswith(f"{self.p.prefix}-{self.p.name[:6]}-{self.s['cycle']}-")

    def _sweep(self):
        """Cancel and book any open order of ours for this cycle that the engine is not tracking
        (e.g. placed by a request that timed out after the exchange had accepted it)."""
        s = self.s
        if self.now() - (s.get("last_sweep") or 0) < self.p.sweep_seconds:
            return
        s["last_sweep"] = self.now()
        added = 0
        for o in self.ex.open_orders():
            if not self._ours_this_cycle(o) or o["id"] in (s["buy_oid"], s["sell_oid"]):
                continue
            o = self.ex.cancel(o["id"])
            new = self._record(o, kind="untracked")
            if o["side"] == "sell":
                added += new
            self.notify(f"{self.p.name}: cycle {s['cycle']}: cancelled an untracked {o['side']} order "
                        f"{o['id']} ({o['size']} lots @ {o['limit_price']}); {new} lots of it had filled and are now booked")
        if added and s["buy_oid"] is not None:              # the resting buy no longer covers the whole short
            buy = self.ex.cancel(s["buy_oid"])
            self._record(buy)
            if buy["filled"] > 0:                           # the target was already being hit: finish it
                s["phase"] = "closing"
                s["closing_since"] = self.now()
                return
            s["buy_oid"] = None                             # placed again below for the full short

    def _check_position(self, short):
        """Alert (once per cycle) if the exchange's short differs from the engine's count twice running."""
        s = self.s
        if short == s["lots"] or short == 0:
            s["mismatch"] = 0
            return
        s["mismatch"] = (s.get("mismatch") or 0) + 1
        if s["mismatch"] >= 2 and not s.get("mismatch_alerted"):
            s["mismatch_alerted"] = True
            self.notify(f"{self.p.name}: WARNING cycle {s['cycle']}: Delta shows short {short} lots but the bot "
                        f"counts {s['lots']}. Check for orders placed by hand or untracked fills.")

    def _cancel_strays(self):
        for o in self.ex.open_orders():
            if self.ours(o):
                self.ex.cancel(o["id"])

    def _record_sell(self, o):
        new = self._record(o)
        self.s["sold_this_step"] += new
        return new

    def _record(self, o, kind=None):
        """Book any lots of this order not yet booked. Returns the newly booked lots."""
        s = self.s
        key = str(o["id"])
        new = o["filled"] - s["recorded"].get(key, 0)
        if new <= 0:
            return 0
        s["recorded"][key] = o["filled"]
        px = o["avg_price"] or o["limit_price"] or s["last_price"]
        rate = self.p.taker_fee if o["limit_price"] is None else self.p.maker_fee
        fee = px * new * self.p.lot_size * rate * (1 + self.p.gst)
        notional = px * new * self.p.lot_size
        if o["side"] == "sell":
            s["lots"] += new
            s["cost"] += px * new
            s["cash"] += notional
        else:
            avg = s["cost"] / s["lots"] if s["lots"] else px
            s["lots"] = max(0, s["lots"] - new)
            s["cost"] = avg * s["lots"]
            s["cash"] -= notional
        s["fees"] += fee
        s["peak_lots"] = max(s["peak_lots"], s["lots"])
        if self.store:
            self.store.trade(self.p.name, s["cycle"], s["step"], o["side"], new, px, fee, o["id"],
                             kind or ("target" if o["side"] == "buy" else "add"), self.now())
        return new

    def _track(self, price):
        s = self.s
        if s["phase"] == "idle" or not s["lots"]:
            return
        notional = s["lots"] * self.p.lot_size * price
        margin = notional / self.p.leverage
        unreal = s["cost"] * self.p.lot_size - notional
        capital = margin - min(0.0, unreal)
        s["peak_margin"] = max(s["peak_margin"], margin)
        s["peak_capital"] = max(s["peak_capital"], capital)
        if self.store:
            self.store.peak(self.p.name, self.now(), s["step"], margin, capital)

    def status(self, price=None):
        s = self.s
        price = price or s["last_price"]
        out = {"strategy": self.p.name, "phase": s["phase"], "cycle": s["cycle"], "step": s["step"],
               "short_lots": s["lots"]}
        if s["phase"] != "idle" and s["lots"] and price:
            out.update({"ref": s["ref"], "avg": round(self.avg_price(), 2), "buy_at": round(self.buy_level(), 2),
                        "sell_at": round(self.sell_level(), 2) if s["step"] < self.p.last else None,
                        "unrealized": round(s["cash"] - s["lots"] * self.p.lot_size * price - s["fees"], 2)})
        return out
