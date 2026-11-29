"""The brain's mandatory uncertainty gates at decision time, for the trading path (variant B's executor).

Kept separate from brain.py on purpose: trading code must never import the brain or the integrity layer (they read
research and shadow stores). This module reads only the screening store's own market events.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import numpy as np
import pandas as pd

FRESH_LAG_S = 55            # same bound as the scheduler's catch-up rule
COMPLETE_SHARE = 0.9
OOD_MIN_SESSIONS = 10
OOD_BAND = (2.5, 97.5)


def _next(day: str) -> str:
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def _market_vol(db: sqlite3.Connection, day: str) -> pd.Series:
    """Median absolute 1-minute return across the watchlist, averaged from the open up to each minute (point in time)."""
    b = pd.read_sql_query("SELECT symbol, ts, close FROM events WHERE late=0 AND ts >= ? AND ts < ? ORDER BY symbol, ts",
                          db, params=(day, _next(day)))
    if b.empty:
        return pd.Series(dtype=float)
    p = b.pivot_table(index="ts", columns="symbol", values="close").sort_index()
    r = np.log(p).diff().abs().median(axis=1)
    v = r.expanding().mean()
    v.index = pd.to_datetime(v.index).hour * 60 + pd.to_datetime(v.index).minute
    return v[~v.index.duplicated(keep="last")]


def gate_context(db: sqlite3.Connection, minute: str, lag_dec: float, have: int, expected: int, catch_up: bool,
                 cache: dict) -> dict:
    """The minute-level uncertainty gates at decision time, from data available then (bars up to this minute; earlier
    sessions' volatility). Used by variant B's executor; identical definitions to gate_table."""
    day, m = minute[:10], pd.Timestamp(minute).hour * 60 + pd.Timestamp(minute).minute
    fresh = bool(lag_dec <= FRESH_LAG_S and not catch_up)
    complete = None if not expected else bool(have / expected >= COMPLETE_SHARE)
    if "days" not in cache or cache.get("asof") != day:
        cache["days"] = [r[0] for r in db.execute("SELECT DISTINCT substr(ts,1,10) FROM events WHERE late=0 AND ts < ? ORDER BY 1", (day,))]
        cache["asof"] = day
        for d in cache["days"]:
            if d not in cache:
                cache[d] = _market_vol(db, d)
    prior = [v[v.index <= m].iloc[-1] for d in cache["days"] for v in [cache[d]] if len(v[v.index <= m])]
    now_v = _market_vol(db, day)
    now_v = now_v[now_v.index <= m]
    if len(now_v) == 0 or len(prior) < OOD_MIN_SESSIONS:
        familiar = None
    else:
        lo, hi = np.percentile(prior, OOD_BAND)
        familiar = bool(lo <= now_v.iloc[-1] <= hi)
    return {"fresh": fresh, "complete": complete, "familiar": familiar}


