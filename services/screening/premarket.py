"""Pre-market shadow selection (operator request 2026-11-30). A SHADOW: it never changes what the bot trades.

Every trading day before the open (09:00-09:14 IST) it ranks the watchlist from data available then and records which
stocks it would trade today, with every input, a decision timestamp and an evidence-ledger entry (so no hindsight can
creep in). After the close it compares, without hindsight in the selection itself:
  * the bot's actual round trips in selected vs not-selected stocks (net per trade);
  * the stocks' own moves: equal-weight open-to-close return of the selected stocks vs the rest;
  * a seeded RANDOM selection of the same size (placebo): selection has to beat chance, not just "the rest".
A reading needs 20 forward sessions (paired by session, block bootstrap). Until then it only accumulates.

Scoring rule, fixed before any result (version PM-1.0; changing it starts a new version and a new count):
  inputs (all known at the previous close):
    rs20 / rs5   20- and 5-session return relative to the watchlist's median (relative strength)
    vol_ratio    previous session volume / its 20-session average (participation)
    atr_pct      14-session average true range / close (risk; very high volatility is penalised)
    bot_record   the bot's own net per round trip in the stock so far, shrunk toward zero (k = 10 trades)
    fa_view      the Fundamental Agent's view at the previous close (supportive > 0, cautious < 0), if recorded
  score = z(rs20) + 0.5 z(rs5) + 0.5 z(vol_ratio) - 0.5 z(atr_pct) + 0.5 z(bot_record) + 0.5 fa_view
  select the top K = 8 of the watchlist (ties: alphabetical). The opening gap is NOT used: Angel One candles start at
  09:15, so the gap is unknown before the open.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

VERSION = "PM-1.0"
K = 8
OPEN_HHMM = "09:15"
MIN_READING_SESSIONS = 20
SEED = 20261130
WEIGHTS = {"rs20": 1.0, "rs5": 0.5, "vol_ratio": 0.5, "atr_pct": -0.5, "bot_record": 0.5}


def store_dir(exp_dir: Path) -> Path:
    return Path(exp_dir) / "premarket"


# ------------------------------------------------------------------ data available before the open
def daily_panel(data_dir: Path, account: Path | None, symbols: list[str], before: str) -> dict[str, pd.DataFrame]:
    """Daily OHLCV per stock for sessions strictly BEFORE `before` (YYYY-MM-DD): the 2-year daily history, extended with
    the live account's own 1-minute bars aggregated per session for the days after it."""
    out = {}
    try:
        from nseql.data.store import Dataset
        ds = Dataset(Path(data_dir) / "angel_daily") if (Path(data_dir) / "angel_daily" / "manifest.json").exists() else None
    except Exception:                                        # noqa: BLE001 - no daily history: the live bars alone
        ds = None
    live = pd.DataFrame()
    if account is not None and (Path(account) / "screening.sqlite").exists():
        con = sqlite3.connect(f"file:{Path(account) / 'screening.sqlite'}?mode=ro", uri=True)
        try:
            live = pd.read_sql_query("SELECT symbol, ts, open, high, low, close, volume FROM events WHERE late=0 AND ts < ?", con, params=(before,))
        finally:
            con.close()
        if len(live):
            live["day"] = live.ts.str[:10]
            live = live.sort_values("ts").groupby(["symbol", "day"]).agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                                                        close=("close", "last"), volume=("volume", "sum")).reset_index()
    for s in symbols:
        parts = []
        if ds is not None and s in ds.symbols("1d"):
            b = ds.bars(s, "1d")
            b = b.assign(day=pd.to_datetime(b.ts).dt.strftime("%Y-%m-%d"))[["day", "open", "high", "low", "close", "volume"]]
            parts.append(b[b.day < before])
        if len(live):
            l = live[live.symbol == s][["day", "open", "high", "low", "close", "volume"]]
            if parts:
                l = l[l.day > (parts[0].day.max() if len(parts[0]) else "")]
            parts.append(l)
        if parts:
            d = pd.concat(parts, ignore_index=True).drop_duplicates("day", keep="last").sort_values("day").reset_index(drop=True)
            out[s] = d[d.day < before]
    return out


def bot_record(account: Path | None, before: str) -> dict[str, tuple[float, int]]:
    """(net rupees per round trip, round trips) per stock from the account's own exits before `before`."""
    if account is None or not (Path(account) / "screening.sqlite").exists():
        return {}
    con = sqlite3.connect(f"file:{Path(account) / 'screening.sqlite'}?mode=ro", uri=True)
    try:
        r = pd.read_sql_query("SELECT symbol, realized_paise FROM paper_fills WHERE side='SELL' AND ts < ?", con, params=(before,))
    finally:
        con.close()
    if r.empty:
        return {}
    g = r.groupby("symbol").realized_paise.agg(["sum", "count"])
    return {s: (float(v["sum"]) / 100 / v["count"], int(v["count"])) for s, v in g.iterrows()}


def fa_views(exp_dir: Path, before: str) -> dict[str, float]:
    """The Fundamental Agent's latest view per stock recorded before `before` (its snapshots are taken after each close)."""
    p = Path(exp_dir) / "fundamental" / "snapshots.sqlite"
    if not p.exists():
        return {}
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        r = pd.read_sql_query("SELECT as_of, symbol, view FROM snapshots WHERE as_of < ?", con, params=(before,))
    finally:
        con.close()
    if r.empty:
        return {}
    r = r.sort_values("as_of").groupby("symbol").tail(1)
    return {s: (float(v) if v is not None and math.isfinite(float(v)) else 0.0) for s, v in zip(r.symbol, r.view)}


# ------------------------------------------------------------------ the selection
def features(panel: dict[str, pd.DataFrame], record: dict, views: dict) -> pd.DataFrame:
    rows = []
    for s, d in panel.items():
        if len(d) < 21:
            continue
        c = d.close.to_numpy(float)
        tr = np.maximum(d.high - d.low, np.maximum((d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs())).to_numpy(float)
        net, n = record.get(s, (0.0, 0))
        rows.append({"symbol": s, "ret20": c[-1] / c[-21] - 1, "ret5": c[-1] / c[-6] - 1,
                     "vol_ratio": float(d.volume.iloc[-1] / max(d.volume.iloc[-21:-1].mean(), 1e-9)),
                     "atr_pct": float(np.nanmean(tr[-14:]) / c[-1]), "bot_record": net * n / (n + 10),
                     "bot_trades": n, "fa_view": views.get(s), "last_session": d.day.iloc[-1]})
    f = pd.DataFrame(rows)
    if f.empty:
        return f
    f["rs20"] = f.ret20 - f.ret20.median()
    f["rs5"] = f.ret5 - f.ret5.median()
    z = lambda x: (x - x.mean()) / x.std(ddof=0) if x.std(ddof=0) > 0 else x * 0
    f["score"] = sum(w * z(f[k]) for k, w in WEIGHTS.items()) + 0.5 * f.fa_view.fillna(0.0).clip(-1, 1)
    return f.sort_values(["score", "symbol"], ascending=[False, True]).reset_index(drop=True)


def select(exp_dir: Path, data_dir: Path, account: Path | None, symbols: list[str], day: str, now: datetime | None = None,
           ledger=None) -> dict:
    """Rank and record today's shadow selection. Called before the open; a call after 09:15 is recorded as late and
    excluded from the forward evidence."""
    now = now or datetime.now()
    f = features(daily_panel(data_dir, account, symbols, day), bot_record(account, day), fa_views(exp_dir, day))
    late = now.strftime("%Y-%m-%d") > day or (now.strftime("%Y-%m-%d") == day and now.strftime("%H:%M") >= OPEN_HHMM)
    rng = np.random.default_rng(SEED + int(day.replace("-", "")))
    pool = sorted(f.symbol) if len(f) else []
    rec = {"version": VERSION, "day": day, "decided_at": now.isoformat(timespec="seconds"), "late": late, "k": K,
           "selected": list(f.symbol[:K]) if len(f) else [], "placebo": sorted(rng.choice(pool, size=min(K, len(pool)), replace=False).tolist()) if pool else [],
           "universe": pool, "inputs": f.round(6).replace({np.nan: None}).to_dict("records") if len(f) else [],
           "note": "shadow selection: recorded before the open, never used for trading" if not late else
                   "recorded AFTER the open: not counted as forward evidence"}
    d = store_dir(exp_dir)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{day}.json"
    if p.exists():                                           # one decision per day; never overwritten
        return json.loads(p.read_text())
    p.write_text(json.dumps(rec, indent=1, default=str))
    if ledger is not None:
        ledger.append("result", f"PREMARKET {day}", {"selected": rec["selected"], "placebo": rec["placebo"], "decided_at": rec["decided_at"],
                                                      "late": late, "version": VERSION})
    return rec


# ------------------------------------------------------------------ evaluation after the close
def evaluate_day(exp_dir: Path, account: Path, day: str) -> dict | None:
    p = store_dir(exp_dir) / f"{day}.json"
    if not p.exists():
        return None
    rec = json.loads(p.read_text())
    con = sqlite3.connect(f"file:{Path(account) / 'screening.sqlite'}?mode=ro", uri=True)
    try:
        bars = pd.read_sql_query("SELECT symbol, ts, open, close FROM events WHERE late=0 AND ts >= ? AND ts < ?", con,
                                 params=(day, day + "T99"))
        fills = pd.read_sql_query("SELECT symbol, realized_paise FROM paper_fills WHERE side='SELL' AND substr(ts,1,10) = ?", con, params=(day,))
    finally:
        con.close()
    moves = {}
    for s, g in bars.sort_values("ts").groupby("symbol"):
        moves[s] = float(g.close.iloc[-1] / g.open.iloc[0] - 1)
    sel, plc = set(rec["selected"]), set(rec["placebo"])
    others = [s for s in rec["universe"] if s not in sel]
    mean = lambda xs: float(np.mean(xs)) if xs else None
    trade = lambda ss: [float(x) / 100 for s, x in zip(fills.symbol, fills.realized_paise) if s in ss]
    t_sel, t_oth = trade(sel), trade(set(others))
    out = {"day": day, "late": rec["late"], "selected_move": mean([moves[s] for s in sel if s in moves]),
           "others_move": mean([moves[s] for s in others if s in moves]), "placebo_move": mean([moves[s] for s in plc if s in moves]),
           "bot_trades_selected": len(t_sel), "bot_net_selected": sum(t_sel), "bot_trades_others": len(t_oth), "bot_net_others": sum(t_oth)}
    p.with_suffix(".eval.json").write_text(json.dumps(out, indent=1))
    return out


def summary(exp_dir: Path) -> dict:
    """Forward evidence so far (on-time selections only)."""
    from nseql.screening.contest import block_bootstrap
    ev = [json.loads(p.read_text()) for p in sorted(store_dir(exp_dir).glob("*.eval.json"))]
    ok = [e for e in ev if not e.get("late") and e.get("selected_move") is not None and e.get("others_move") is not None]
    def paired(a, b):
        d = np.array([e[a] - e[b] for e in ok if e.get(a) is not None and e.get(b) is not None])
        if len(d) < 2:
            return {"sessions": int(len(d))}
        ci = block_bootstrap(d)
        r = ("too few sessions" if len(d) < MIN_READING_SESSIONS else "ahead (interval above zero)" if ci["low"] > 0 else
             "behind (interval below zero)" if ci["high"] < 0 else "indistinguishable")
        return {"sessions": int(len(d)), "mean_daily_difference": ci["mean"], "ci": [ci["low"], ci["high"]], "reading": r}
    ts = sum(e["bot_trades_selected"] for e in ok)
    to = sum(e["bot_trades_others"] for e in ok)
    latest = sorted(store_dir(exp_dir).glob("????-??-??.json"))
    return {"version": VERSION, "sessions_evaluated": len(ok), "late_excluded": sum(1 for e in ev if e.get("late")),
            "selected_vs_others": paired("selected_move", "others_move"), "selected_vs_random": paired("selected_move", "placebo_move"),
            "bot": {"trades_selected": ts, "net_per_trade_selected": (sum(e["bot_net_selected"] for e in ok) / ts) if ts else None,
                    "trades_others": to, "net_per_trade_others": (sum(e["bot_net_others"] for e in ok) / to) if to else None},
            "latest": json.loads(latest[-1].read_text()) if latest else None, "min_sessions": MIN_READING_SESSIONS,
            "note": "shadow only: the bot's trading is unchanged; a reading needs 20 on-time sessions"}
