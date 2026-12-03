"""Durable storage for the screening loop (one SQLite file, WAL mode).

    events        every 1-minute bar received, keyed (symbol, ts). A second copy of the same event is
                  ignored; a copy with DIFFERENT values is kept in `event_conflicts` and not applied
                  (first value wins). Bars that arrive after their minute was processed are stored
                  with late=1 and not applied either.
    cycles        one row per processed minute: latency, freshness, eligible/evaluated counts, gaps.
    signals       actionable decisions (BUY / EXIT ...), keyed (config_id, bar_ts), with the allocator's outcome
                  (accepted / rejected / deferred), its reason and the ranking score.
    paper_orders  the FORWARD PAPER LEDGER of the screening loop, keyed (config_id, decided_at, side).
                  Separate from the backtest ledgers (historical research) and the paper-session
                  journals; nothing here is ever sent to a broker.
    configs       the registered configurations (for listing and filtering).
"""
from __future__ import annotations

import json
import sqlite3
from collections import deque
from statistics import median
import threading
import time
from functools import wraps
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (symbol TEXT NOT NULL, ts TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
  volume REAL, source TEXT, received_at REAL, late INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (symbol, ts));
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS event_conflicts (symbol TEXT, ts TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
  source TEXT, received_at REAL);
CREATE TABLE IF NOT EXISTS cycles (minute TEXT PRIMARY KEY, processed_at REAL, latency_ms REAL, lag_s REAL, mode TEXT,
  status TEXT, symbols_with_data INTEGER, symbols_expected INTEGER, closed TEXT, eligible INTEGER, evaluated INTEGER,
  skipped_pending INTEGER, stale_skips INTEGER, counts TEXT, fills INTEGER);
CREATE TABLE IF NOT EXISTS signals (config_id TEXT NOT NULL, bar_ts TEXT NOT NULL, horizon TEXT, symbol TEXT, decision TEXT,
  price REAL, reason TEXT, PRIMARY KEY (config_id, bar_ts));
CREATE INDEX IF NOT EXISTS ix_signals_ts ON signals(bar_ts);
CREATE TABLE IF NOT EXISTS paper_orders (order_key TEXT PRIMARY KEY, config_id TEXT, symbol TEXT, side TEXT, horizon TEXT,
  decided_at TEXT, status TEXT, fill_ts TEXT, qty INTEGER, price REAL, product TEXT, charges_paise INTEGER, realized_paise INTEGER);
CREATE TABLE IF NOT EXISTS journal (fill_key TEXT PRIMARY KEY, ts TEXT, config_id TEXT, symbol TEXT, side TEXT,
  minute_of_session INTEGER, stock_move REAL, trend REAL, vol_session REAL, market_move REAL, breadth REAL, regime TEXT, news_60m INTEGER);
CREATE INDEX IF NOT EXISTS ix_journal_ts ON journal(ts);
CREATE TABLE IF NOT EXISTS paper_fills (fill_key TEXT PRIMARY KEY, order_key TEXT, config_id TEXT, symbol TEXT, side TEXT, ts TEXT,
  qty INTEGER, price REAL, charges_paise INTEGER, realized_paise INTEGER);
CREATE INDEX IF NOT EXISTS ix_fills_order ON paper_fills(order_key);
CREATE TABLE IF NOT EXISTS raw_payloads (id INTEGER PRIMARY KEY AUTOINCREMENT, fetched_at REAL, provider TEXT, endpoint TEXT,
  symbol TEXT, token TEXT, req_from TEXT, req_to TEXT, status TEXT, error TEXT, n_rows INTEGER, sha256 TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS ix_raw_payloads_sym ON raw_payloads(symbol, fetched_at);
CREATE TABLE IF NOT EXISTS raw_candles (payload_id INTEGER, symbol TEXT, provider_ts TEXT, ts TEXT, open REAL, high REAL, low REAL,
  close REAL, volume REAL, row_sha TEXT);
CREATE INDEX IF NOT EXISTS ix_raw_candles ON raw_candles(symbol, ts);
CREATE TABLE IF NOT EXISTS discrepancies (day TEXT, symbol TEXT, field TEXT, ours REAL, theirs REAL, rel_diff REAL, source TEXT,
  independent INTEGER, recorded_at REAL, note TEXT);
CREATE TABLE IF NOT EXISTS event_quarantine (symbol TEXT, ts TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
  source TEXT, received_at REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS refusals (minute TEXT, reason TEXT, n INTEGER, PRIMARY KEY (minute, reason));
CREATE TABLE IF NOT EXISTS portfolio_events (ts TEXT, event TEXT, detail TEXT, PRIMARY KEY (ts, event));
CREATE TABLE IF NOT EXISTS configs (id TEXT PRIMARY KEY, idx INTEGER, symbol TEXT, timeframe TEXT, horizon TEXT, family TEXT,
  params TEXT, stop_pct REAL, status TEXT NOT NULL DEFAULT 'active');
CREATE INDEX IF NOT EXISTS ix_configs_h ON configs(horizon, family);
CREATE INDEX IF NOT EXISTS ix_orders_cfg ON paper_orders(config_id, side, realized_paise, charges_paise);
"""


def _locked(fn):
    """One connection is shared by the scheduler thread, API requests and replay jobs: serialise access."""
    @wraps(fn)
    def w(self, *a, **k):
        with self._lock:
            return fn(self, *a, **k)
    return w


def _iso(ts) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%dT%H:%M:%S")


def bar_defect(o: float, h: float, l: float, c: float, v: float) -> str | None:
    """Why a 1-minute bar is impossible (None if it is plausible). Corrupt input is quarantined, never traded on.
    Only physically impossible values are refused; a large but possible move is kept (circuit moves are real)."""
    import math
    if not all(math.isfinite(x) for x in (o, h, l, c, v)):
        return "non-finite value"
    if min(o, h, l, c) <= 0:
        return "price not positive"
    if v < 0:
        return "negative volume"
    tol = 5e-4 * max(o, h, l, c)                # vendor rounding is tolerated; a real inconsistency is not
    if h < max(o, c, l) - tol or l > min(o, c, h) + tol:
        return "high/low inconsistent with open/close"
    return None


# A bar that is possible in isolation but implausible next to the same stock's recent minutes (seen 2026-11-30 from 15:21:
# Angel One candles whose "volume" was the day's running total and whose price sat ~3% away, then snapped back). Such a
# bar is quarantined like an impossible one: it never reaches the engine, so nothing is filled, stopped or valued on it.
SUSPECT_MIN_BARS = 20          # good minutes of this session before the check applies (the open is often wild)
SUSPECT_VOL_X = 20             # volume at least this many times the stock's median minute volume ...
SUSPECT_MOVE = 0.015           # ... AND the price this far from the last good minute's close, or
SUSPECT_DAY_SHARE = 0.9        # ... AND the volume at least this share of the whole session's volume so far
SUSPECT_WINDOW = 30            # recent good minutes used for the median


def bar_suspect(o: float, c: float, v: float, prev_close: float, med_vol: float, day_vol: float, n: int) -> str | None:
    """Why a POSSIBLE bar is still not trusted (None if it fits this stock's recent minutes of the same session).
    A real large move is kept unless it also comes with a volume that one minute cannot have."""
    if n < SUSPECT_MIN_BARS or med_vol <= 0 or prev_close <= 0 or v < SUSPECT_VOL_X * med_vol:
        return None
    move = max((o / prev_close - 1, c / prev_close - 1), key=abs)
    if abs(move) > SUSPECT_MOVE:
        return (f"suspect: volume {v:,.0f} is {v / med_vol:.0f}x this stock's usual minute and the price is {move:+.1%} "
                f"from the last good minute")
    if day_vol > 0 and v >= SUSPECT_DAY_SHARE * day_vol:
        return f"suspect: volume {v:,.0f} looks like the session's running total ({v / day_vol:.0%} of the volume so far), not one minute"
    return None


class ScreeningStore:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = Path(path)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        for table, col, typ in (("paper_orders", "requested_qty", "INTEGER"), ("paper_orders", "reason", "TEXT"),
                                ("signals", "alloc_status", "TEXT"), ("signals", "alloc_reason", "TEXT"), ("signals", "alloc_score", "REAL"),
                                ("cycles", "equity_inr", "REAL"), ("cycles", "cash_inr", "REAL"), ("cycles", "halted", "INTEGER"),
                                ("cycles", "decided_at", "TEXT"), ("cycles", "arrived_at", "REAL"), ("cycles", "earliest_fill", "TEXT"),
                                ("cycles", "paper_killed", "INTEGER"), ("cycles", "paper_continuous", "TEXT"),
                                ("journal", "price_action", "TEXT")):
            cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:                                  # runs created before these columns existed
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        # Strategy Universe reads per-configuration signal counts; this index answers them without a table scan
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_signals_cfg ON signals(decision, config_id, alloc_status)")
        # dashboard reads by fill time (today's trades, charts); without it every page refresh scanned all orders
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_orders_fill ON paper_orders(fill_ts)")
        self._readers = threading.local()
        self._ctx: dict[str, dict] = {}         # per symbol: recent good minutes of the current session (suspect check)

    def _context(self, symbol: str, ts: str) -> dict:
        day = ts[:10]
        cx = self._ctx.get(symbol)
        if cx is None or cx["day"] != day:      # first bar of the session for this symbol (or after a restart): from the store
            rows = self.db.execute("SELECT ts, close, volume FROM events WHERE symbol = ? AND ts >= ? AND ts < ? ORDER BY ts",
                                   (symbol, day, ts)).fetchall()
            vols = [float(r[2]) for r in rows]
            cx = {"day": day, "last_ts": rows[-1][0] if rows else "", "close": float(rows[-1][1]) if rows else 0.0,
                  "vols": deque(vols[-SUSPECT_WINDOW:], maxlen=SUSPECT_WINDOW), "day_vol": sum(vols), "n": len(rows)}
            self._ctx[symbol] = cx
        return cx

    def _suspect(self, row: tuple) -> str | None:
        symbol, ts, o, _h, _l, c, v = row
        cx = self._context(symbol, ts)
        if ts <= cx["last_ts"]:                 # a re-sent or out-of-order bar: the duplicate/conflict rules handle it
            return None
        return bar_suspect(o, c, v, cx["close"], median(cx["vols"]) if cx["vols"] else 0.0, cx["day_vol"], cx["n"])

    def _remember(self, row: tuple) -> None:
        cx = self._context(row[0], row[1])
        if row[1] > cx["last_ts"]:
            cx.update(last_ts=row[1], close=row[5], day_vol=cx["day_vol"] + row[6], n=cx["n"] + 1)
            cx["vols"].append(row[6])

    def reader(self) -> sqlite3.Connection:
        """A read-only connection for this thread (WAL: readers never wait for the minute loop's writes, and never make it
        wait). Dashboard queries use this instead of the writer connection and its lock."""
        c = getattr(self._readers, "c", None)
        if c is None:
            c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            c.row_factory = sqlite3.Row
            self._readers.c = c
        return c

    # ------------------------------------------------------------------ events
    @_locked
    def add_events(self, bars: list[dict], *, processed_upto: str | None, source: str) -> dict:
        """bars: dicts with symbol, ts, open, high, low, close, volume. Returns counts by outcome."""
        out = {"accepted": 0, "duplicate": 0, "conflict": 0, "late": 0, "quarantined": 0}
        now = time.time()
        cur = self.db.cursor()
        cur.execute("BEGIN")
        try:
            for b in bars:
                ts = _iso(b["ts"])
                late = 1 if processed_upto is not None and ts <= processed_upto else 0
                row = (b["symbol"], ts, float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]), float(b["volume"]))
                bad = bar_defect(*row[2:]) or self._suspect(row)
                if bad:                         # impossible or implausible bar: never reaches the engine; kept for inspection
                    cur.execute("INSERT INTO event_quarantine VALUES (?,?,?,?,?,?,?,?,?,?)", (*row, source, now, bad))
                    out["quarantined"] += 1
                    continue
                cur.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?)", (*row, source, now, late))
                if cur.rowcount == 1:
                    out["late" if late else "accepted"] += 1
                    self._remember(row)
                    continue
                old = cur.execute("SELECT open, high, low, close, volume FROM events WHERE symbol=? AND ts=?", row[:2]).fetchone()
                if tuple(old) == row[2:]:
                    out["duplicate"] += 1
                else:
                    cur.execute("INSERT INTO event_conflicts VALUES (?,?,?,?,?,?,?,?,?)", (*row, source, now))
                    out["conflict"] += 1
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            self._ctx.clear()                   # rebuilt from what was actually stored
            raise
        return out

    @_locked
    def add_raw(self, records: list[dict]) -> int:
        """Provider answers exactly as received (append-only). Each candle row is also kept with the provider's own
        timestamp text and its normalized end-of-minute time, so any stored or quarantined bar links back to its source."""
        import hashlib
        n = 0
        cur = self.db.cursor()
        cur.execute("BEGIN")
        try:
            for r in records:
                rows = r.get("rows")
                payload = json.dumps(rows, separators=(",", ":"), default=str) if rows is not None else None
                sha = hashlib.sha256(payload.encode()).hexdigest() if payload is not None else None
                cur.execute("INSERT INTO raw_payloads (fetched_at, provider, endpoint, symbol, token, req_from, req_to, status, error, "
                            "n_rows, sha256, payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (r.get("fetched_at"), r.get("provider"), r.get("endpoint"), r.get("symbol"), r.get("token"), r.get("req_from"),
                             r.get("req_to"), r.get("status"), r.get("error"), len(rows) if rows is not None else None, sha, payload))
                pid = cur.lastrowid
                if r.get("candle"):                     # a candle the lab BUILT from these ticks (SmartStream)
                    cd = r["candle"]
                    span = f"ticks {rows[0][0]}..{rows[-1][0]} ms ({len(rows)})" if rows else "no ticks"
                    rs = hashlib.sha256(json.dumps(cd, default=str).encode()).hexdigest()[:16]
                    cur.execute("INSERT INTO raw_candles VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (pid, r.get("symbol"), span, cd[0][:19], *[float(x) for x in cd[1:6]], rs))
                    n += 1
                    continue
                if r.get("endpoint") not in (None, "getCandleData"):
                    n += 1
                    continue
                for row in rows or []:
                    if not isinstance(row, (list, tuple)) or len(row) < 6:
                        cur.execute("INSERT INTO raw_candles VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    (pid, r.get("symbol"), str(row)[:200], None, None, None, None, None, None, "schema: unexpected row shape"))
                        continue
                    try:
                        end = (pd.Timestamp(row[0]).tz_convert("Asia/Kolkata").tz_localize(None) + pd.Timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
                    except (ValueError, TypeError):
                        end = None
                    rs = hashlib.sha256(json.dumps(list(row[:6]), default=str).encode()).hexdigest()[:16]
                    cur.execute("INSERT INTO raw_candles VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (pid, r.get("symbol"), str(row[0]), end, *[float(x) if x is not None else None for x in row[1:6]], rs))
                n += 1
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return n

    def raw_for(self, symbol: str, ts: str) -> list[dict]:
        """Every provider answer that carried this symbol's candle for minute `ts` (normalized, end-stamped)."""
        q = ("SELECT p.id, p.fetched_at, p.provider, p.endpoint, p.sha256, c.provider_ts, c.open, c.high, c.low, c.close, c.volume "
             "FROM raw_candles c JOIN raw_payloads p ON p.id = c.payload_id WHERE c.symbol = ? AND c.ts = ? ORDER BY p.fetched_at")
        cols = ("payload_id", "fetched_at", "provider", "endpoint", "payload_sha256", "provider_ts", "open", "high", "low", "close", "volume")
        return [dict(zip(cols, r)) for r in self.db.execute(q, (symbol, _iso(ts))).fetchall()]

    @_locked
    def quarantine(self, bars: list[dict], *, source: str, reason: str) -> int:
        """Keep bars that will not be used, with the reason (nothing received is dropped without a record)."""
        now = time.time()
        rows = [(b["symbol"], _iso(b["ts"]), float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]), float(b["volume"]),
                 source, now, reason) for b in bars]
        self.db.executemany("INSERT INTO event_quarantine VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    @_locked
    def add_discrepancies(self, rows: list[dict]) -> int:
        now = time.time()
        self.db.executemany("INSERT INTO discrepancies VALUES (?,?,?,?,?,?,?,?,?,?)",
                            [(r["day"], r["symbol"], r["field"], r["ours"], r["theirs"], r["rel_diff"], r["source"],
                              1 if r.get("independent") else 0, now, r.get("note", "")) for r in rows])
        return len(rows)

    @_locked
    def pending_minutes(self, after: str | None, upto: str) -> list[str]:
        q = "SELECT DISTINCT ts FROM events WHERE late = 0 AND ts <= ?" + (" AND ts > ?" if after else "") + " ORDER BY ts"
        return [r[0] for r in self.db.execute(q, (upto, after) if after else (upto,))]

    @_locked
    def decision_record(self, minute: str):
        """A committed decision is replayed with its original timing and halt state."""
        return self.db.execute("SELECT decided_at, earliest_fill, paper_killed, paper_continuous FROM cycles "
                               "WHERE minute = ? AND status = 'processed'", (minute,)).fetchone()

    def decided_at(self, minute: str) -> str | None:
        row = self.decision_record(minute)
        return row["decided_at"] if row is not None else None

    def pending_exits(self) -> list[dict]:
        """Durable working quantities, including while the engine is restoring its checkpoint."""
        return [dict(row) for row in self.reader().execute(
            "SELECT o.config_id, o.symbol, o.horizon, o.decided_at, "
            "o.requested_qty - COALESCE((SELECT SUM(f.qty) FROM paper_fills f WHERE f.order_key=o.order_key),0) AS remaining_qty "
            "FROM paper_orders o WHERE o.side='SELL' AND o.status='pending' ORDER BY o.decided_at, o.config_id"
        )]

    def arrived_at(self, ts: str) -> float | None:
        return self.db.execute("SELECT MAX(received_at) FROM events WHERE ts = ? AND late = 0", (ts,)).fetchone()[0]

    def bars_at(self, ts: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT symbol, open, high, low, close, volume FROM events WHERE ts = ? AND late = 0 ORDER BY symbol", (ts,)).fetchall()

    # ------------------------------------------------------------------ results
    @_locked
    def record(self, cycle: dict, signals: list[tuple], orders: list[tuple], fills: list[tuple], done: list[tuple] = (),
               events: list[tuple] = (), refusals: list[tuple] = (), journal: list[tuple] = ()) -> None:
        """orders: (order_key, config_id, symbol, side, horizon, decided_at, status, requested_qty, reason)
        fills: (fill_key, order_key, config_id, symbol, side, ts, qty, price, charges_paise, realized_paise)
        done: (status, last_fill_ts, filled_qty, avg_price, product, charges_paise, realized_paise, reason, order_key)"""
        cycle = {"equity_inr": None, "cash_inr": None, "halted": None, "decided_at": None, "arrived_at": None, "earliest_fill": None, "paper_killed": None, "paper_continuous": None, **cycle}
        cur = self.db.cursor()
        cur.execute("BEGIN")
        try:
            cur.execute("INSERT OR IGNORE INTO cycles (minute, processed_at, latency_ms, lag_s, mode, status, symbols_with_data, symbols_expected, "
                        "closed, eligible, evaluated, skipped_pending, stale_skips, counts, fills, equity_inr, cash_inr, halted, decided_at, arrived_at, "
                        "earliest_fill, paper_killed, paper_continuous) VALUES "
                        "(:minute,:processed_at,:latency_ms,:lag_s,:mode,:status,:symbols_with_data,:symbols_expected,:closed,:eligible,"
                        ":evaluated,:skipped_pending,:stale_skips,:counts,:fills,:equity_inr,:cash_inr,:halted,:decided_at,:arrived_at,:earliest_fill,:paper_killed,:paper_continuous)", cycle)
            cur.executemany("INSERT OR IGNORE INTO signals (config_id, bar_ts, horizon, symbol, decision, price, reason, alloc_status, alloc_reason, "
                            "alloc_score) VALUES (?,?,?,?,?,?,?,?,?,?)", signals)
            cur.executemany("INSERT OR IGNORE INTO paper_orders (order_key, config_id, symbol, side, horizon, decided_at, status, requested_qty, reason) "
                            "VALUES (?,?,?,?,?,?,?,?,?)", orders)
            cur.executemany("INSERT OR IGNORE INTO paper_fills VALUES (?,?,?,?,?,?,?,?,?,?)", fills)
            cur.executemany("UPDATE paper_orders SET status=?, fill_ts=?, qty=?, price=?, product=?, charges_paise=?, realized_paise=?, "
                            "reason=? WHERE order_key=? AND status='pending'", done)
            cur.executemany("INSERT OR IGNORE INTO portfolio_events VALUES (?,?,?)", events)
            cur.executemany("INSERT OR IGNORE INTO refusals VALUES (?,?,?)", refusals)
            cur.executemany("INSERT OR IGNORE INTO journal (fill_key, ts, config_id, symbol, side, minute_of_session, stock_move, trend, vol_session, "
                            "market_move, breadth, regime, news_60m, price_action) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            [tuple(j) + ((None,) if len(j) == 13 else ()) for j in journal])
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    @_locked
    def register_configs(self, rows: list[tuple]) -> None:
        if self.db.execute("SELECT COUNT(*) FROM configs").fetchone()[0] == len(rows):
            return
        cur = self.db.cursor()
        cur.execute("BEGIN")
        cur.execute("DELETE FROM configs")
        cur.executemany("INSERT INTO configs (id, idx, symbol, timeframe, horizon, family, params, stop_pct) VALUES (?,?,?,?,?,?,?,?)", rows)
        cur.execute("COMMIT")

    @_locked
    def counts(self) -> dict:
        q = lambda s: self.db.execute(s).fetchone()[0]
        return {"events": q("SELECT COUNT(*) FROM events"), "late_events": q("SELECT COUNT(*) FROM events WHERE late=1"),
                "event_conflicts": q("SELECT COUNT(*) FROM event_conflicts"), "cycles": q("SELECT COUNT(*) FROM cycles"),
                "signals": q("SELECT COUNT(*) FROM signals"), "paper_orders": q("SELECT COUNT(*) FROM paper_orders WHERE status != 'rejected'"),
                "paper_refused": q("SELECT COALESCE(SUM(n), 0) FROM refusals"),
                "paper_filled": q("SELECT COUNT(*) FROM paper_orders WHERE status='filled'"), "paper_fills": q("SELECT COUNT(*) FROM paper_fills"),
                "portfolio_events": q("SELECT COUNT(*) FROM portfolio_events")}

    @_locked
    def page(self, table: str, *, where: dict | None = None, order: str, limit: int = 50, offset: int = 0,
             extra: list[tuple[str, list]] | None = None) -> dict:
        allowed = {"signals": {"horizon", "symbol", "decision", "config_id", "alloc_status"}, "paper_orders": {"horizon", "symbol", "side", "status", "config_id"},
                   "paper_fills": {"symbol", "side", "config_id", "order_key"}, "portfolio_events": {"event"}, "refusals": {"reason"},
                   "cycles": {"status"}, "configs": {"horizon", "family", "timeframe", "symbol", "status"}}
        if table not in allowed:
            raise ValueError(table)
        clauses, args = [], []
        for k, v in (where or {}).items():
            if v is None or v == "":
                continue
            if k not in allowed[table]:
                raise ValueError(f"cannot filter {table} by {k}")
            clauses.append(f"{k} = ?")
            args.append(v)
        for clause, a in extra or []:                      # fixed, code-defined clauses (never user text) with bound arguments
            clauses.append(clause)
            args.extend(a)
        w = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = self.db.execute(f"SELECT COUNT(*) FROM {table}{w}", args).fetchone()[0]
        rows = [dict(r) for r in self.db.execute(f"SELECT * FROM {table}{w} ORDER BY {order} LIMIT ? OFFSET ?", [*args, limit, offset])]
        for r in rows:
            for k in ("counts", "params", "closed"):
                if k in r and isinstance(r[k], str):
                    try:
                        r[k] = json.loads(r[k])
                    except ValueError:
                        pass
        return {"total": total, "limit": limit, "offset": offset, "rows": rows}
