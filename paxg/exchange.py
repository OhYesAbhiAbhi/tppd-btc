"""Two interchangeable exchanges for the ladder engine.

LiveExchange  - real orders on Delta Exchange India (prod or testnet) for one perpetual.
SimExchange   - simulated fills on live prices for the paper strategies (and the tests).

Both return orders in one normalized shape:
    {"id", "client_id", "side": "buy"|"sell", "size", "filled", "avg_price",
     "limit_price", "state": "open"|"closed"|"cancelled", "reduce_only"}
and positions as {"short": lots short (>= 0), "entry_price": float or None}.
"""
import itertools
import time

from delta_client import DeltaAPIError


def round_tick(price, tick):
    return round(round(price / tick) * tick, 8)


def norm_order(o):
    size = int(o.get("size") or 0)
    unfilled = int(o.get("unfilled_size") if o.get("unfilled_size") is not None else size)
    st = o.get("state")
    state = "open" if st in ("open", "pending") else ("closed" if st == "closed" else "cancelled")
    avg = o.get("average_fill_price")
    return {
        "id": o.get("id"), "client_id": o.get("client_order_id") or "", "side": o.get("side"),
        "size": size, "filled": size - unfilled,
        "avg_price": float(avg) if avg not in (None, "") else None,
        "limit_price": float(o["limit_price"]) if o.get("limit_price") not in (None, "") else None,
        "state": state, "reduce_only": str(o.get("reduce_only")).lower() == "true",
        "commission": float(o.get("paid_commission") or 0),
    }


class LiveExchange:
    live = True

    def __init__(self, client, symbol, sleep=time.sleep):
        self.c = client
        self.symbol = symbol
        self.sleep = sleep
        p = client.product(symbol)
        self.product_id = p["id"]
        self.tick = float(p.get("tick_size") or 0.01)

    def set_leverage(self, lev):
        self.c.set_leverage(self.product_id, lev)

    def place(self, side, size, limit_price=None, reduce_only=False, client_id=""):
        body = {"product_id": self.product_id, "size": int(size), "side": side,
                "order_type": "market_order" if limit_price is None else "limit_order",
                "client_order_id": client_id[:32]}
        if limit_price is not None:
            body["limit_price"] = f"{round_tick(limit_price, self.tick):.8f}".rstrip("0").rstrip(".")
            body["time_in_force"] = "gtc"
        if reduce_only:
            body["reduce_only"] = "true"           # Delta takes it as a string
        o = norm_order(self.c.place_order(**body))
        if limit_price is None:                       # market order: wait for its fill price
            for _ in range(20):
                if o["state"] != "open" and o["avg_price"] is not None:
                    break
                self.sleep(0.5)
                o = self.order(o["id"])
        return o

    def cancel(self, oid):
        """Cancel; returns the order's final state (it may have filled meanwhile)."""
        try:
            self.c.cancel_order(oid, self.product_id)
        except DeltaAPIError:
            pass                                      # already filled / cancelled: read it back
        return self.order(oid)

    def order(self, oid):
        return norm_order(self.c.get_order(oid))

    def open_orders(self):
        return [norm_order(o) for o in self.c.open_orders(self.product_id)]

    def position(self):
        p = self.c.position(self.product_id) or {}
        size = int(p.get("size") or 0)
        ep = p.get("entry_price")
        return {"short": max(0, -size), "long": max(0, size),
                "entry_price": float(ep) if ep not in (None, "") else None}


class SimExchange:
    """Fills a limit buy when price <= limit, a limit sell when price >= limit; a limit that is
    already through the market fills at once at the current price (taker), like a real exchange.
    Paper fills are always whole (no partials) unless a test asks for one."""
    live = False

    def __init__(self, tick=0.01, state=None):
        self.tick = tick
        self.price = None
        self.orders = {}
        self.short = 0
        self.cost = 0.0                                # sum of price * lots of the open short
        self.seq = itertools.count(1)
        if state:
            self.load(state)

    # -- persistence (paper books survive restarts) ---------------------------
    def dump(self):
        return {"price": self.price, "orders": self.orders, "short": self.short, "cost": self.cost,
                "seq": next(self.seq)}

    def load(self, d):
        self.price = d.get("price")
        self.orders = {int(k): v for k, v in (d.get("orders") or {}).items()}
        self.short = d.get("short", 0)
        self.cost = d.get("cost", 0.0)
        self.seq = itertools.count(d.get("seq", 1))

    # -- market data -----------------------------------------------------------
    def on_price(self, price):
        self.price = price
        for o in sorted(self.orders.values(), key=lambda o: o["id"]):
            if o["state"] != "open":
                continue
            if (o["side"] == "buy" and price <= o["limit_price"]) or \
               (o["side"] == "sell" and price >= o["limit_price"]):
                self._fill(o, o["size"] - o["filled"], o["limit_price"])

    def _fill(self, o, lots, px):
        if o["side"] == "buy" and o["reduce_only"]:
            lots = min(lots, self.short)
        if lots <= 0:
            o["state"] = "cancelled"
            return
        prev = o["filled"]
        o["avg_price"] = ((o["avg_price"] or 0) * prev + px * lots) / (prev + lots)
        o["filled"] = prev + lots
        if o["side"] == "sell":
            self.short += lots
            self.cost += px * lots
        else:
            avg = self.cost / self.short if self.short else 0
            self.short -= lots
            self.cost = avg * self.short
        if o["filled"] >= o["size"]:
            o["state"] = "closed"
        elif o["reduce_only"] and self.short == 0:
            o["state"] = "cancelled"

    def partial_fill(self, oid, lots, px=None):          # tests only
        o = self.orders[oid]
        self._fill(o, lots, px if px is not None else o["limit_price"])

    # -- the exchange interface ---------------------------------------------
    def set_leverage(self, lev):
        pass

    def place(self, side, size, limit_price=None, reduce_only=False, client_id=""):
        if self.price is None:
            raise DeltaAPIError("no price yet")
        oid = next(self.seq)
        o = {"id": oid, "client_id": client_id, "side": side, "size": int(size), "filled": 0,
             "avg_price": None, "limit_price": None if limit_price is None else round_tick(limit_price, self.tick),
             "state": "open", "reduce_only": reduce_only, "commission": 0.0}
        self.orders[oid] = o
        crosses = limit_price is None or \
            (side == "buy" and self.price <= o["limit_price"]) or (side == "sell" and self.price >= o["limit_price"])
        if crosses:
            self._fill(o, o["size"], self.price)
        return dict(o)

    def cancel(self, oid):
        o = self.orders.get(oid)
        if o is None:
            raise DeltaAPIError(f"unknown order {oid}")
        if o["state"] == "open":
            o["state"] = "cancelled"
        return dict(o)

    def order(self, oid):
        if oid not in self.orders:
            raise DeltaAPIError(f"unknown order {oid}")
        return dict(self.orders[oid])

    def open_orders(self):
        return [dict(o) for o in self.orders.values() if o["state"] == "open"]

    def position(self):
        return {"short": self.short, "long": 0,
                "entry_price": (self.cost / self.short) if self.short else None}

    def prune(self, keep=50):
        """Drop old finished orders so the saved paper book stays small."""
        done = sorted(k for k, o in self.orders.items() if o["state"] != "open")
        for k in done[:-keep] if len(done) > keep else []:
            del self.orders[k]

