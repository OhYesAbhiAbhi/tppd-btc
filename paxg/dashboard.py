"""Read-only performance dashboard for the PAXG ladder bot (for investors).

Reads data/paxg.db (opened read-only) and data/state_<strategy>.json and serves one private page:
    overall totals -> day by day -> cycle by cycle -> each fill of a cycle.
No account name, API key, order id or anything else identifying is ever sent to the page.

    python dashboard.py serve          # 127.0.0.1:$PAXG_DASH_PORT (default 8097); Caddy maps /paxg/* to it
    python dashboard.py new-token      # print a fresh random token for PAXG_DASH_TOKEN
    python dashboard.py json           # print the data the page shows (no server)
Open: https://<domain>/paxg/<PAXG_DASH_TOKEN>

Settings (.env, all optional except the token):
    PAXG_DASH_TOKEN     secret part of the link; the page answers 404 without it
    PAXG_DASH_PORT      8097
    PAXG_DASH_STRATEGY  live8          strategy shown by default
    PAXG_DASH_SINCE     2026-11-28 21:55   (IST) live strategy: ignore cycles that started earlier (paper leftovers)
    PAXG_DASH_EXCLUDE   live8:1        strategy:cycle pairs never shown (comma separated)
    PAXG_DASH_PAPER     false          true = also offer the paper strategies, labelled SIMULATED
    PAXG_DASH_TITLE     PAXG Ladder Strategy
"""
import hmac
import json
import os
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from config import Config

IST = timezone(timedelta(hours=5, minutes=30))
LIVE = "live8"
LABELS = {"live8": ("Live", "$8 fixed step", False),
          "paper7": ("Simulated", "$7 fixed step", True),
          "widen8": ("Simulated", "$8 widening step", True)}


def _env(name, default):
    v = os.environ.get(name, "")
    return v.strip() if v.strip() else default


class Settings:
    def __init__(self):
        self.token = _env("PAXG_DASH_TOKEN", "")
        self.port = int(_env("PAXG_DASH_PORT", "8097"))
        self.strategy = _env("PAXG_DASH_STRATEGY", LIVE)
        self.since = parse_ist(_env("PAXG_DASH_SINCE", "2026-11-28 21:55"))
        self.exclude = set()
        for item in _env("PAXG_DASH_EXCLUDE", "live8:1").split(","):
            if ":" in item:
                s, c = item.strip().split(":", 1)
                if c.strip().isdigit():
                    self.exclude.add((s.strip(), int(c)))
        self.paper = _env("PAXG_DASH_PAPER", "false").lower() in ("1", "true", "yes", "on")
        self.title = _env("PAXG_DASH_TITLE", "PAXG Ladder Strategy")
        self.data = Path(Config.DATA_DIR)
        self.lot_size = Config.LOT_SIZE

    def strategies(self):
        out = [self.strategy]
        if self.paper:
            out += [s for s in LABELS if s != self.strategy]
        return out


def parse_ist(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=IST).timestamp()
    except ValueError:
        return 0.0


def fmt_ts(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %Y, %H:%M") if ts else ""


def fmt_day(day):
    try:
        return datetime.strptime(day, "%Y-%m-%d").strftime("%a %d %b %Y")
    except ValueError:
        return day


def r2(x):
    return round(float(x or 0), 4)      # 1-lot cycles earn cents: keep 4 decimals


def _connect(path):
    if not path.exists():
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def _open_cycle(st, strategy, db):
    """The cycle still running (from the bot's own state file), or None."""
    try:
        saved = json.loads((st.data / f"state_{strategy}.json").read_text())
    except (OSError, ValueError):
        return None
    e = saved.get("engine") or {}
    if strategy == LIVE and saved.get("mode") != "live":
        return None
    lots = int(e.get("lots") or 0)
    if e.get("phase") in (None, "idle") or lots <= 0:
        return None
    start = e.get("cycle_start") or 0
    if strategy == LIVE and start and start < st.since:
        return None
    price = e.get("last_price")
    unreal = None
    if price:
        unreal = r2(e.get("cash", 0) - lots * st.lot_size * price - e.get("fees", 0))
    fills = _fills(db, strategy, e.get("cycle"), start - 5, None) if db else []
    return {"cycle": e.get("cycle"), "steps": int(e.get("step") or 0) + 1, "short_lots": lots,
            "avg_price": r2(e["cost"] / lots) if e.get("cost") else None, "price": r2(price) if price else None,
            "unrealized": unreal, "fees": r2(e.get("fees")), "since": fmt_ts(start), "start_ts": start,
            "peak_capital": r2(e.get("peak_capital")), "fills": fills}


def _fills(db, strategy, cycle, t0, t1):
    q = "SELECT ts, side, lots, price, fee, kind, step FROM trades WHERE strategy=? AND cycle=? AND ts>=?"
    args = [strategy, cycle, t0]
    if t1 is not None:
        q += " AND ts<=?"
        args.append(t1)
    rows = db.execute(q + " ORDER BY ts", args).fetchall()
    return [{"time": fmt_ts(ts), "side": side, "lots": lots, "price": r2(px), "fee": round(fee or 0, 4),
             "kind": {"add": "Sell (step)", "target": "Buy (target)", "cleanup": "Buy (market finish)",
                  "untracked": "Sell (duplicate order)" if side == "sell" else "Buy (duplicate order)"}.get(
                 kind, kind), "step": (step or 0) + 1} for ts, side, lots, px, fee, kind, step in rows]


def build(st, strategy):
    """Everything the page shows for one strategy, as plain JSON-able data."""
    kind, desc, simulated = LABELS.get(strategy, ("Simulated", strategy, True))
    out = {"strategy": strategy, "label": f"{kind} · {desc}", "simulated": simulated,
           "generated": fmt_ts(datetime.now(IST).timestamp()), "cycles": [], "days": [], "open": None}
    db = _connect(st.data / "paxg.db")
    if db is None:
        out["totals"] = _totals([], None)
        return out
    try:
        since = st.since if strategy == LIVE else 0
        rows = db.execute("SELECT cycle, start_ts, end_ts, day, depth, peak_lots, pnl, fees, peak_margin, "
                          "peak_capital, reason FROM cycles WHERE strategy=? ORDER BY end_ts", (strategy,)).fetchall()
        cycles = []
        for (cyc, start, end, day, depth, peak_lots, pnl, fees, pmargin, pcap, reason) in rows:
            if (strategy, cyc) in st.exclude or (start or end or 0) < since:
                continue
            cycles.append({"n": len(cycles) + 1, "cycle": cyc, "day": day, "start": fmt_ts(start), "end": fmt_ts(end),
                           "start_ts": start, "end_ts": end, "minutes": round(((end or 0) - (start or 0)) / 60, 1),
                           "steps": (depth or 0) + 1, "peak_lots": peak_lots, "net": r2(pnl), "fees": r2(fees),
                           "gross": r2((pnl or 0) + (fees or 0)), "peak_margin": r2(pmargin),
                           "peak_capital": r2(pcap), "win": (pnl or 0) > 0,
                           "fills": _fills(db, strategy, cyc, (start or 0) - 5, (end or 0) + 5)})
        cum = peak = 0.0
        for c in cycles:
            cum += c["net"]
            peak = max(peak, cum)
            c["cum"] = r2(cum)
            c["drawdown"] = r2(cum - peak)
        days = {}
        for c in cycles:
            d = days.setdefault(c["day"], {"day": c["day"], "cycles": 0, "wins": 0, "losses": 0, "net": 0.0,
                                           "fees": 0.0, "max_steps": 0, "peak_capital": 0.0})
            d["cycles"] += 1
            d["wins" if c["win"] else "losses"] += 1
            d["net"] += c["net"]
            d["fees"] += c["fees"]
            d["max_steps"] = max(d["max_steps"], c["steps"])
            d["peak_capital"] = max(d["peak_capital"], c["peak_capital"])
        # daily_peaks is not used: on the go-live day it also holds the earlier paper run's peaks.
        out["open"] = _open_cycle(st, strategy, db)
    finally:
        db.close()
    if out["open"]:
        day = datetime.now(IST).strftime("%Y-%m-%d")
        d = days.setdefault(day, {"day": day, "cycles": 0, "wins": 0, "losses": 0, "net": 0.0, "fees": 0.0,
                                  "max_steps": 0, "peak_capital": 0.0})
        d["max_steps"] = max(d["max_steps"], out["open"]["steps"])
        d["peak_capital"] = max(d["peak_capital"], out["open"]["peak_capital"])
        d["open"] = True
    cum = 0.0
    for d in sorted(days.values(), key=lambda x: x["day"]):
        d["net"], d["fees"], d["peak_capital"] = r2(d["net"]), r2(d["fees"]), r2(d["peak_capital"])
        cum += d["net"]
        d["cum"] = r2(cum)
        d["label"] = fmt_day(d["day"])
    out["cycles"] = cycles
    out["days"] = sorted(days.values(), key=lambda x: x["day"], reverse=True)
    out["totals"] = _totals(cycles, out["open"], out["days"])
    return out


def _totals(cycles, open_cycle, days=()):
    wins = sum(1 for c in cycles if c["win"])
    net = sum(c["net"] for c in cycles)
    fees = sum(c["fees"] for c in cycles)
    peak_cap = max([c["peak_capital"] for c in cycles] + [d["peak_capital"] for d in days] +
                   [open_cycle["peak_capital"] if open_cycle else 0] + [0])
    streak, best_streak, cur = "", 0, 0
    for c in cycles:
        cur = cur + 1 if c["win"] else 0
        best_streak = max(best_streak, cur)
    if cycles:
        last = cycles[-1]["win"]
        n = 0
        for c in reversed(cycles):
            if c["win"] != last:
                break
            n += 1
        streak = f"{n} {'win' if last else 'loss'}{'s' if n > 1 and last else ('es' if n > 1 else '')}"
    first = min([c["start_ts"] for c in cycles if c["start_ts"]] + [open_cycle["start_ts"] if open_cycle and
                                                                     open_cycle["start_ts"] else 9e12])
    return {"cycles": len(cycles), "wins": wins, "losses": len(cycles) - wins,
            "win_rate": round(100 * wins / len(cycles), 1) if cycles else None,
            "net": r2(net), "fees": r2(fees), "gross": r2(net + fees),
            "avg_cycle": r2(net / len(cycles)) if cycles else None,
            "max_steps": max([c["steps"] for c in cycles] + [open_cycle["steps"] if open_cycle else 0] + [0]),
            "peak_capital": r2(peak_cap),
            "return_pct": round(100 * net / peak_cap, 2) if peak_cap > 0 and cycles else None,
            "max_drawdown": r2(min([c["drawdown"] for c in cycles] + [0])),
            "best": r2(max(c["net"] for c in cycles)) if cycles else None,
            "worst": r2(min(c["net"] for c in cycles)) if cycles else None,
            "days": len(days), "streak": streak, "best_streak": best_streak,
            "running_since": fmt_ts(first) if first < 9e12 else "",
            "open_unrealized": open_cycle["unrealized"] if open_cycle else None}


def payload(st):
    return {"title": st.title, "default": st.strategy,
            "strategies": {s: build(st, s) for s in st.strategies()}}


# ------------------------------------------------------------------ web
PAGE = (Path(__file__).with_name("dashboard.html"))


def render(st):
    data = json.dumps(payload(st)).replace("</", "<\\/")
    return PAGE.read_text().replace("__TITLE__", st.title).replace("__DATA__", data)


class Handler(BaseHTTPRequestHandler):
    st = None

    def log_message(self, fmt, *args):     # no access log (the token is in the path)
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        st = self.st
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts and parts[0] == "paxg":
            parts = parts[1:]
        if not st.token or not parts or not hmac.compare_digest(parts[0].encode(), st.token.encode()):
            return self._send(404, "Not found", "text/plain")
        try:
            if len(parts) == 1:
                return self._send(200, render(st))
            if parts[1:] == ["data.json"]:
                return self._send(200, json.dumps(payload(st)), "application/json")
        except Exception as e:                # never show a traceback to a visitor
            print(f"dashboard error: {e!r}", file=sys.stderr)
            return self._send(500, "Temporarily unavailable", "text/plain")
        return self._send(404, "Not found", "text/plain")


def serve(st):
    if len(st.token) < 16:
        raise SystemExit("Set PAXG_DASH_TOKEN (16+ characters) in .env first:  python dashboard.py new-token")
    Handler.st = st
    srv = ThreadingHTTPServer(("127.0.0.1", st.port), Handler)
    print(f"PAXG dashboard on 127.0.0.1:{st.port}", flush=True)
    srv.serve_forever()


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    st = Settings()
    if cmd == "new-token":
        print(secrets.token_urlsafe(18))
    elif cmd == "json":
        print(json.dumps(payload(st), indent=1))
    elif cmd == "serve":
        serve(st)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
