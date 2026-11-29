"""NIFTY 0.4011% level (phase "Autonomous edge discovery", 2026-11-29): a MARKET-BEHAVIOUR hypothesis, not a strategy.

Claim (external, operator-supplied): the level 0.4011% below the close of the first completed regular 5-minute candle
behaves abnormally (reversal, retracement or breakdown).

Predeclared definitions (fixed before any data is seen; changing them is a new study):
  reference   close of the first completed 5-minute candle of the regular session (the 09:16..09:20 one-minute bars)
  level       reference x (1 - d); the claim is d = 0.4011%
  touch       the first one-minute bar from 09:21 whose low is at or below level x (1 + 0.02%)
  reaction    15 minutes after the touch: fwd = close(t+15) / level - 1
              reversal if fwd >= +0.10%, breakdown if fwd <= -0.10%, else neutral
  compared with (each session contributes at most one touch per level, so sessions are the independent unit):
    nearby percentage levels 0.30 / 0.35 / 0.45 / 0.50%; 200 random levels with d uniform in [0.20%, 0.60%] (seeded);
    the opening-range low (09:15-09:30); a volatility-scaled level (reference x (1 - 0.25 x previous session's range %))
  test        is the claimed level's mean reaction, or reversal share, different from the comparison levels?
              Welch tests against each fixed comparison, a placebo rank against the random levels, BH across all of them.
No entry or exit rule is invented: the study never trades.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

VERSION = "lv-1.0"
CLAIM_D = 0.004011
NEARBY = (0.0030, 0.0035, 0.0045, 0.0050)
TOUCH_TOL, HORIZON, MOVE = 0.0002, 15, 0.0010
N_RANDOM, RANDOM_RANGE, SEED = 200, (0.0020, 0.0060), 11
ALPHA = 0.05


def _sessions(m1: pd.DataFrame):
    b = m1.sort_values("ts").copy()
    b["day"] = b.ts.dt.strftime("%Y-%m-%d")
    for d, g in b.groupby("day"):
        yield d, g.reset_index(drop=True)


def _reaction(g: pd.DataFrame, level: float) -> float | None:
    after = g[g.ts.dt.strftime("%H:%M") >= "09:21"].reset_index(drop=True)
    hit = np.where(after.low.to_numpy() <= level * (1 + TOUCH_TOL))[0]
    if not len(hit) or hit[0] + HORIZON >= len(after):
        return None
    return float(after.close.iloc[hit[0] + HORIZON] / level - 1)


def reactions(m1: pd.DataFrame) -> pd.DataFrame:
    """One row per session and level with the 15-minute reaction (None = level not touched)."""
    rng = np.random.default_rng(SEED)
    rand = rng.uniform(*RANDOM_RANGE, N_RANDOM)
    rows, prev_range = [], None
    for d, g in _sessions(m1):
        first5 = g[(g.ts.dt.strftime("%H:%M") >= "09:16") & (g.ts.dt.strftime("%H:%M") <= "09:20")]
        if len(first5) < 5:
            prev_range = (g.high.max() - g.low.min()) / g.close.iloc[-1] if len(g) else prev_range
            continue
        ref = float(first5.close.iloc[-1])
        levels = {"claim 0.4011%": ref * (1 - CLAIM_D)} | {f"nearby {x:.2%}": ref * (1 - x) for x in NEARBY}
        orl = g[g.ts.dt.strftime("%H:%M") <= "09:30"].low.min()
        levels["opening-range low"] = float(orl)
        if prev_range:
            levels["volatility-scaled"] = ref * (1 - 0.25 * prev_range)
        for i, x in enumerate(rand):
            levels[f"random {i}"] = ref * (1 - x)
        for name, lv in levels.items():
            rows.append({"day": d, "level": name, "fwd": _reaction(g, lv)})
        prev_range = (g.high.max() - g.low.min()) / g.close.iloc[-1]
    return pd.DataFrame(rows)


def study(m1: pd.DataFrame, source: str) -> dict:
    from scipy import stats as st
    from nseql.screening.integrity import bh
    r = reactions(m1).dropna()
    if r.empty:
        return {"version": VERSION, "source": source, "status": "insufficient evidence", "reason": "no session touched any level"}
    def summ(x):
        x = x.to_numpy()
        return {"touches": int(len(x)), "mean_fwd": float(x.mean()) if len(x) else None,
                "reversal_share": float((x >= MOVE).mean()) if len(x) else None, "breakdown_share": float((x <= -MOVE).mean()) if len(x) else None}
    claim = r[r.level == "claim 0.4011%"].fwd
    fixed = [l for l in r.level.unique() if not l.startswith("random") and l != "claim 0.4011%"]
    tests = []
    for l in fixed:
        other = r[r.level == l].fwd
        p = float(st.ttest_ind(claim, other, equal_var=False).pvalue) if len(claim) >= 2 and len(other) >= 2 else None
        tests.append({"against": l, **summ(other), "p": p})
    rnd = r[r.level.str.startswith("random")].groupby("level").fwd.mean()
    placebo_p = float((np.abs(rnd - rnd.mean()) >= abs(claim.mean() - rnd.mean())).mean()) if len(rnd) and len(claim) else None
    tests.append({"against": f"{len(rnd)} random levels", "mean_fwd": float(rnd.mean()) if len(rnd) else None, "p": placebo_p})
    ok = bh([t["p"] for t in tests], ALPHA)
    sessions = int(r.day.nunique())
    special = sum(ok) > 0 and len(claim) >= 30
    status = ("insufficient evidence" if len(claim) < 30 else
              "abnormal behaviour (exploratory: forward sessions needed)" if special else "no abnormal behaviour found")
    return {"version": VERSION, "source": source, "sessions": sessions, "claim": summ(claim),
            "tests": [{**t, "bh_pass": bool(k)} for t, k in zip(tests, ok)], "status": status,
            "definitions": {"touch_tolerance": TOUCH_TOL, "horizon_min": HORIZON, "move": MOVE, "random_levels": N_RANDOM, "seed": SEED},
            "note": "market-behaviour hypothesis; no entry or exit rule is implied or invented"}
