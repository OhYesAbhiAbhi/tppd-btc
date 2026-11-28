"""Heikin Ashi entry filter: start a new cycle only when the last COMPLETED candle is not bullish."""
import time

RES_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400}


def heikin_ashi(candles):
    """candles oldest-first dicts with open/high/low/close -> list of (ha_open, ha_close)."""
    out, ho, hc = [], None, None
    for c in candles:
        o, h, l, cl = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
        nc = (o + h + l + cl) / 4
        no = (o + cl) / 2 if ho is None else (ho + hc) / 2
        ho, hc = no, nc
        out.append((ho, hc))
    return out


class HAFilter:
    def __init__(self, client, symbol, resolution="15m", enabled=True, now=time.time, log=None):
        self.c, self.symbol, self.res = client, symbol, resolution
        self.sec = RES_SECONDS[resolution]
        self.enabled = enabled
        self.now = now
        self.log = log
        self._bucket = None
        self._ok = None

    def allows_entry(self):
        if not self.enabled:
            return True
        bucket = int(self.now() // self.sec)
        if bucket == self._bucket and self._ok is not None:
            return self._ok
        end = bucket * self.sec                       # start of the candle still forming
        cs = self.c.candles(self.symbol, self.res, end - self.sec * 60, end)
        done = [c for c in cs if int(c["time"]) + self.sec <= end]
        if len(done) < 10:                             # not enough history: be safe, wait
            return False
        ho, hc = heikin_ashi(done)[-1]
        self._ok = not (hc > ho)
        self._bucket = bucket
        if self.log:
            self.log(f"HA {self.res} last candle {'bullish - new cycles wait' if not self._ok else 'not bullish - entries allowed'}"
                     f" (ha_open {ho:.2f}, ha_close {hc:.2f})")
        return self._ok
