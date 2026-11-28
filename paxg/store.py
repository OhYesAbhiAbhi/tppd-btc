"""Trade log and daily summary for all strategies (SQLite, data/paxg.db)."""
import csv
import sqlite3
import time
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (ts REAL, day TEXT, strategy TEXT, cycle INT, step INT, side TEXT,
    lots INT, price REAL, fee REAL, order_id TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS cycles (strategy TEXT, cycle INT, start_ts REAL, end_ts REAL, day TEXT, depth INT,
    peak_lots INT, pnl REAL, fees REAL, peak_margin REAL, peak_capital REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS daily_peaks (day TEXT, strategy TEXT, max_depth INT, peak_margin REAL,
    peak_capital REAL, PRIMARY KEY (day, strategy));
"""


def ist_day(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")


class Store:
    def __init__(self, path, peak_flush_seconds=60):
        self.db = sqlite3.connect(str(path))
        self.db.executescript(SCHEMA)
        self.peak_flush_seconds = peak_flush_seconds
        self._peaks = {}           # (day, strategy) -> [depth, margin, capital]
        self._flushed = {}

    def trade(self, strategy, cycle, step, side, lots, price, fee, order_id, kind, ts):
        self.db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (ts, ist_day(ts), strategy, cycle, step, side, lots, price, fee, str(order_id), kind))
        self.db.commit()

    def cycle(self, strategy, cycle, start, end, depth, peak_lots, pnl, fees, peak_margin, peak_capital, reason):
        self.db.execute("INSERT INTO cycles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (strategy, cycle, start, end, ist_day(end), depth, peak_lots, pnl, fees,
                         peak_margin, peak_capital, reason))
        self.db.commit()
        self.peak(strategy, end, depth, peak_margin, 0.0, force=True)

    def peak(self, strategy, ts, depth, margin, capital, force=False):
        key = (ist_day(ts), strategy)
        cur = self._peaks.get(key)
        if cur is None:
            row = self.db.execute("SELECT max_depth, peak_margin, peak_capital FROM daily_peaks WHERE day=? AND strategy=?",
                                  key).fetchone()
            cur = list(row) if row else [0, 0.0, 0.0]
        new = [max(cur[0], depth), max(cur[1], margin), max(cur[2], capital)]
        self._peaks[key] = new
        if new != cur and (force or ts - self._flushed.get(key, 0) >= self.peak_flush_seconds):
            self.flush_peaks(ts)

    def flush_peaks(self, ts=None):
        ts = ts or time.time()
        for key, v in self._peaks.items():
            self.db.execute("INSERT OR REPLACE INTO daily_peaks VALUES (?,?,?,?,?)", (key[0], key[1], v[0], v[1], v[2]))
            self._flushed[key] = ts
        self.db.commit()

    # ------------------------------------------------------------- reports
    def strategies(self):
        rows = self.db.execute("SELECT DISTINCT strategy FROM trades UNION SELECT DISTINCT strategy FROM daily_peaks")
        return sorted(r[0] for r in rows)

    def day_summary(self, day, live_status=None):
        """One row per strategy for an IST day, plus totals since the start."""
        self.flush_peaks()
        live_status = {s["strategy"]: s for s in (live_status or [])}
        out = []
        for st in sorted(set(self.strategies()) | set(live_status)):
            c = self.db.execute("SELECT COUNT(*), COALESCE(SUM(pnl),0), COALESCE(SUM(fees),0), COALESCE(MAX(depth),0) "
                                "FROM cycles WHERE strategy=? AND day=?", (st, day)).fetchone()
            p = self.db.execute("SELECT max_depth, peak_margin, peak_capital FROM daily_peaks WHERE strategy=? AND day=?",
                                (st, day)).fetchone() or (0, 0.0, 0.0)
            tot = self.db.execute("SELECT COUNT(*), COALESCE(SUM(pnl),0), COALESCE(MAX(depth),0), "
                                  "COALESCE(MAX(peak_capital),0) FROM cycles WHERE strategy=?", (st,)).fetchone()
            allp = self.db.execute("SELECT COALESCE(MAX(max_depth),0), COALESCE(MAX(peak_margin),0), "
                                   "COALESCE(MAX(peak_capital),0) FROM daily_peaks WHERE strategy=?", (st,)).fetchone()
            ls = live_status.get(st, {})
            out.append({"day": day, "strategy": st, "cycles": c[0], "pnl": round(c[1], 2), "fees": round(c[2], 2),
                        "max_depth": max(c[3], p[0]), "peak_margin": round(p[1], 2), "peak_capital": round(p[2], 2),
                        "open_step": ls.get("step") if ls.get("phase") not in (None, "idle") else None,
                        "open_unrealized": ls.get("unrealized"),
                        "total_cycles": tot[0], "total_pnl": round(tot[1], 2), "total_max_depth": max(tot[2], allp[0]),
                        "total_peak_margin": round(allp[1], 2), "total_peak_capital": round(max(tot[3], allp[2]), 2)})
        return out

    def write_summary_csv(self, path, rows):
        new = not path.exists()
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["day"])
            if new:
                w.writeheader()
            w.writerows(rows)

    def export_trades(self, path):
        cur = self.db.execute("SELECT * FROM trades ORDER BY ts")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow([d[0] for d in cur.description])
            w.writerows(cur)


def format_summary(rows):
    if not rows:
        return "no trades yet"
    lines = [f"PAXG ladder - {rows[0]['day']} (IST)"]
    for r in rows:
        open_txt = f", open at step {r['open_step']} ({r['open_unrealized']:+.2f})" if r["open_step"] is not None \
            and r["open_unrealized"] is not None else ""
        lines.append(f"{r['strategy']}: {r['cycles']} cycles, PnL ${r['pnl']:+.2f} (fees ${r['fees']:.2f}), "
                     f"depth {r['max_depth']}, peak margin ${r['peak_margin']:.0f}, peak capital ${r['peak_capital']:.0f}"
                     f"{open_txt} | since start: ${r['total_pnl']:+.2f} over {r['total_cycles']} cycles, "
                     f"max depth {r['total_max_depth']}, peak capital ${r['total_peak_capital']:.0f}")
    return "\n".join(lines)
