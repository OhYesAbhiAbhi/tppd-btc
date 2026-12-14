"""Check the bot's trade log against Delta's own fills, and book any fill the bot missed.

    python reconcile.py            report only (changes nothing)
    python reconcile.py --apply    also book the missed fills and correct each cycle's PnL
                                   (backs up data/paxg.db first; safe while the bot runs)

Why: until the duplicate-order fix, a failed order read made the bot place a second copy of a resting
order. Both could fill, but only the tracked one was booked. The bot then bought the extra lots back at
market to finish the cycle and booked that buy as a loss (live8 cycle 191, 7 Dec 2026: shown -$22.38,
really about +$0.03).

Each Delta fill is matched to the bot's trades by order id. Lots Delta filled that the bot never booked
are added to the live8 cycle whose time span holds the fill (kind "untracked"), and that cycle's PnL
and fees are adjusted by exactly those fills. Fills outside every cycle are only reported.
"""
import shutil
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

from config import Config
from delta_client import DeltaClient, iso_us
from store import ist_day

STRATEGY = "live8"
SINCE = "2026-11-28 21:55"      # go-live (IST); earlier rows are paper leftovers


def since_ts():
    from datetime import datetime, timedelta, timezone
    return datetime.strptime(SINCE, "%Y-%m-%d %H:%M").replace(tzinfo=timezone(timedelta(hours=5, minutes=30))).timestamp()


def fee_for(price, lots, role):
    rate = Config.MAKER_FEE if role == "maker" else Config.TAKER_FEE
    return price * lots * Config.LOT_SIZE * rate * (1 + Config.GST)


def plan(db, fills, t0):
    """(missing, outside): missing = {(cycle, rowid): [(ts, side, lots, price, fee, order_id)]}."""
    booked = defaultdict(int)
    for oid, lots in db.execute("SELECT order_id, SUM(lots) FROM trades WHERE strategy=? AND ts>=? GROUP BY order_id",
                                (STRATEGY, t0 - 60)):
        booked[str(oid)] = lots
    cycles = db.execute("SELECT cycle, rowid, start_ts, end_ts FROM cycles WHERE strategy=? AND end_ts>=? ORDER BY start_ts",
                        (STRATEGY, t0)).fetchall()
    missing, outside = defaultdict(list), []
    for f in fills:                                   # oldest first: book the earliest fills of an order first
        oid, lots = str(f.get("order_id")), int(f.get("size") or 0)
        take = min(lots, booked.get(oid, 0))
        booked[oid] = booked.get(oid, 0) - take
        extra = lots - take
        if extra <= 0:
            continue
        ts = iso_us(f["created_at"]) / 1e6
        px = float(f.get("price"))
        row = (ts, f.get("side"), extra, px, fee_for(px, extra, f.get("role")), oid)
        cyc = next(((c, rid) for c, rid, s, e in cycles if (s or 0) - 5 <= ts <= (e or 0) + 5), None)
        (missing[cyc].append(row) if cyc is not None else outside.append(row))
    return missing, outside


def main(argv):
    apply = "--apply" in argv
    data = Path(Config.DATA_DIR)
    path = data / "paxg.db"
    t0 = since_ts()
    c = DeltaClient(Config.API_KEY, Config.API_SECRET, Config.DELTA_ENV)
    pid = c.product(Config.SYMBOL)["id"]
    fills = c.fills(pid, int(t0 * 1e6), int(time.time() * 1e6))
    db = sqlite3.connect(str(path), timeout=10)
    missing, outside = plan(db, fills, t0)
    print(f"Delta fills since {SINCE} IST: {len(fills)}")
    if not missing and not outside:
        print("OK: every Delta fill is in the bot's books.")
        return
    from dashboard import fmt_ts
    for cyc, rid in sorted(missing):
        rows = missing[(cyc, rid)]
        old = db.execute("SELECT pnl FROM cycles WHERE rowid=?", (rid,)).fetchone()[0]
        delta = sum((r[3] * r[2] * Config.LOT_SIZE) * (1 if r[1] == "sell" else -1) - r[4] for r in rows)
        print(f"cycle {cyc}: {len(rows)} missed fill(s), PnL {old:+.4f} -> {old + delta:+.4f}")
        for ts, side, lots, px, fee, oid in rows:
            print(f"    {fmt_ts(ts)}  {side} {lots} @ {px}  order {oid}")
    for ts, side, lots, px, fee, oid in outside:
        print(f"outside any cycle (not booked): {fmt_ts(ts)} {side} {lots} @ {px} order {oid}")
    if not apply:
        print("\nReport only. Run with --apply to book the missed fills.")
        return
    backup = data / f"paxg.db.before-reconcile-{time.strftime('%Y%m%d-%H%M%S')}"
    db.close()
    src = sqlite3.connect(str(path))
    dst = sqlite3.connect(str(backup))
    src.backup(dst)
    dst.close()
    src.close()
    db = sqlite3.connect(str(path), timeout=10)
    with db:
        for (cyc, rid), rows in missing.items():
            delta_cash = sum(r[3] * r[2] * Config.LOT_SIZE * (1 if r[1] == "sell" else -1) for r in rows)
            delta_fee = sum(r[4] for r in rows)
            for ts, side, lots, px, fee, oid in rows:
                db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (ts, ist_day(ts), STRATEGY, cyc, None, side, lots, px, fee, oid, "untracked"))
            db.execute("UPDATE cycles SET pnl = pnl + ?, fees = fees + ? WHERE rowid=?",
                       (delta_cash - delta_fee, delta_fee, rid))
    print(f"\nBooked. Backup of the old database: {backup}")


if __name__ == "__main__":
    main(sys.argv)
