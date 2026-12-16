"""Failure intelligence: for every methodology, from RECORDED evidence only, answer
   1. How could this be misleading us?   2. Where, when and under what conditions does it lose?
   3. What conditions require us to stop?  4. What evidence would justify restarting?  5. What would invalidate it?

Extends the existing Evidence Integrity layer (integrity.py: round trips, Page-Hinkley, placebo, bias audit, cash
reconciliation, the hash-chained ledger and the kill switch). It does not create a second risk engine:
  * statistics come from integrity.round_trips / daily_returns and integrity.page_hinkley;
  * halts use the existing mechanisms: a strategy suspension refuses that strategy's NEW entries in the executor; a
    portfolio halt and a system emergency both engage the existing kill switch (entries off, exits always allowed);
  * every suspension, recovery check, resumption and invalidation is an entry in the existing protected ledger.

Thresholds are FROZEN: FAILURE_CRITERIA is registered (hashed) in the ledger before it is applied, and a later version may
only be equal or stricter (never looser). Conditions are judged on PROSPECTIVE evidence: round trips that started after
the criteria were frozen, so thresholds chosen after seeing last week's losses are not then tested on those same losses.
Nothing restarts because time passed: resuming needs every recovery check passed plus an operator.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

import numpy as np
import pandas as pd

VERSION = "fi-1.0"
SEED = 20261201

# Frozen before any evaluation. Direction: "max" = breach when value >= threshold, "min" = breach when value <= threshold.
FAILURE_CRITERIA = {
    "version": VERSION,
    "strategy": {      # level 1: one methodology (a rule family) stops opening new positions; exits continue
        "F1_losing": {"text": "loses money after costs with statistical support: one-sided p < 0.05 for a mean net per round trip "
                              "below 0, on at least 30 prospective round trips", "min_trades": 30, "p": 0.05},
        "F2_deteriorating": {"text": "Page-Hinkley alarm on net per round trip (at least 30 prospective round trips)", "min_trades": 30},
        "F3_drawdown": {"text": "the methodology's own cumulative net falls 1.5% of starting capital below its peak", "dd_frac": 0.015},
    },
    "portfolio": {     # level 2: the whole account stops opening positions (kill switch); exits continue
        "P1_drawdown": {"text": "account equity 6% or more below its peak (integrity rule S3)", "dd_frac": 0.06},
        "P2_repeated_loss_limit": {"text": "the daily loss limit was hit on 2 or more of the last 5 sessions", "hits": 2, "window": 5},
        "P3_deterioration": {"text": "integrity rule S4: Page-Hinkley alarm while the placebo shows no skill"},
    },
    "system": {        # level 3: emergency, data or record cannot be trusted (kill switch); exits continue
        "E1_lookahead": {"text": "integrity rule S1: a fill earlier than its decision allows, or a trade on retrospective data"},
        "E2_ledger": {"text": "integrity rule S2: the evidence ledger's hash chain is broken or an anchor does not match"},
        "E3_financial_record": {"text": "integrity rule S5: cash differs from the fills by more than Rs 1, or a recorded day changed"},
        "E4_data_integrity": {"text": "more than 40% of a session's minutes were catch-up, or more than 50 candles were refused as "
                                       "suspicious in one session", "catch_up_share": 0.40, "refused": 50},
    },
    "invalidation": {  # the methodology is abandoned; a successor must be a NEW, separately registered methodology
        "X1_negative_edge": {"text": "after at least 100 prospective round trips, the 95% upper bound of the mean net per round trip "
                                     "is below 0 (it does not make money after costs even in the favourable case)", "min_trades": 100},
    },
    "recovery": ["data integrity restored: the last session had no suspicious candles and under 20% catch-up minutes",
                 "financial reconciliation: cash matches the fills and every recorded day's digest still verifies",
                 "revalidation recorded after the suspension (a strategy needs a passed out-of-sample re-check; a portfolio or "
                 "system halt needs the integrity report free of active triggers)",
                 "an operator approves the resumption, with a reason"],
}
# Numeric thresholds that may only get stricter in a later version (path, direction)
STRICTNESS = [("strategy.F1_losing.p", "up"), ("strategy.F1_losing.min_trades", "down"), ("strategy.F2_deteriorating.min_trades", "down"),
              ("strategy.F3_drawdown.dd_frac", "down"), ("portfolio.P1_drawdown.dd_frac", "down"), ("portfolio.P2_repeated_loss_limit.hits", "down"),
              ("system.E4_data_integrity.catch_up_share", "down"), ("system.E4_data_integrity.refused", "down"),
              ("invalidation.X1_negative_edge.min_trades", "down")]


def criteria_hash(c: dict = FAILURE_CRITERIA) -> str:
    return hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()


def _get(c: dict, path: str):
    for k in path.split("."):
        c = c[k]
    return c


def loosened(old: dict, new: dict) -> list[str]:
    """Thresholds that `new` makes LOOSER than `old` (any entry here means the new version is refused)."""
    out = []
    for path, d in STRICTNESS:
        a, b = _get(old, path), _get(new, path)
        if (d == "down" and b > a) or (d == "up" and b < a):
            out.append(f"{path}: {a} -> {b}")
    return out


def freeze(ledger, criteria: dict = FAILURE_CRITERIA, at: str | None = None) -> dict:
    """Register the criteria in the protected ledger before they are applied. A new version that loosens any threshold of
    the version in force is refused. Returns the version in force (with its freeze time)."""
    frozen = [e for e in ledger.entries("failure_criteria")]
    if frozen:
        cur = frozen[-1]["body"]
        if cur["hash"] == criteria_hash(criteria):
            return cur
        bad = loosened(cur["criteria"], criteria)
        if bad:
            raise PermissionError("failure thresholds may only get stricter; refused: " + "; ".join(bad))
    body = {"version": criteria["version"], "hash": criteria_hash(criteria), "criteria": criteria,
            "frozen_at": at or datetime.now().isoformat(timespec="seconds")}
    ledger.append("failure_criteria", criteria["version"], body)
    return body


# ================================================================================================ failure statistics
def streaks(net: pd.Series) -> dict:
    runs, c = [], 0
    for x in (net.to_numpy() < 0):
        if x:
            c += 1
        elif c:
            runs.append(c)
            c = 0
    current = c
    if c:
        runs.append(c)
    return {"max_consecutive_losses": int(max(runs, default=0)), "current_losing_streak": int(current), "losing_runs": len(runs),
            "mean_losing_run": round(float(np.mean(runs)), 2) if runs else 0.0}


def losing_periods(daily: pd.Series, top: int = 5) -> list[dict]:
    """Peak-to-trough episodes of the cumulative daily P&L (rupees): start, trough, recovery (or still open), depth, length."""
    if daily.empty:
        return []
    cum = daily.cumsum()
    peak = cum.cummax().clip(lower=0.0)          # the account starts at its peak (0): a first-day loss is a drawdown
    dd = cum - peak
    out, start = [], None
    for i, (d, v) in enumerate(dd.items()):
        if v < 0 and start is None:
            start = i
        if start is not None and (v >= 0 or i == len(dd) - 1):
            seg = dd.iloc[start:i + 1] if v < 0 else dd.iloc[start:i]
            out.append({"from_peak_after": str(dd.index[start - 1])[:10] if start > 0 else "the start",
                        "first_losing_session": str(dd.index[start])[:10], "trough": str(seg.idxmin())[:10],
                        "recovered": str(d)[:10] if v >= 0 else None, "depth_inr": round(float(seg.min()), 2),
                        "sessions": int(len(seg))})
            start = None
    return sorted(out, key=lambda e: e["depth_inr"])[:top]


def heatmap(rt: pd.DataFrame, rows: str = "weekday", cols: str = "hour") -> dict:
    """Net P&L, round trips and win rate by (weekday x entry hour) or another pair of columns. Empty cells are absent, not 0."""
    if rt.empty:
        return {"rows": [], "cols": [], "cells": []}
    t = pd.to_datetime(rt["entry_ts"])
    df = rt.assign(weekday=t.dt.day_name().str[:3], hour=t.dt.strftime("%H:00"))
    g = df.groupby([rows, cols])["net"].agg(["sum", "count", lambda s: float((s > 0).mean())]).reset_index()
    g.columns = [rows, cols, "net", "n", "win"]
    order = {"weekday": ["Mon", "Tue", "Wed", "Thu", "Fri"]}
    r_ = [x for x in order.get(rows, sorted(df[rows].unique())) if x in set(df[rows])]
    return {"rows": r_, "cols": sorted(df[cols].unique()), "cells": [{"row": a, "col": b, "net_inr": round(n, 2), "trades": int(c), "win_rate": round(w, 3)}
                                                                      for a, b, n, c, w in g.itertuples(index=False)]}


def tails(rt: pd.DataFrame, daily: pd.Series) -> dict:
    net = rt["net"].to_numpy() if len(rt) else np.array([])
    k = max(1, int(np.ceil(0.05 * len(net)))) if len(net) else 0
    worst = np.sort(net)[:k] if len(net) else np.array([])
    return {"worst_trade_inr": round(float(net.min()), 2) if len(net) else None,
            "expected_shortfall_5pct_inr": round(float(worst.mean()), 2) if len(worst) else None,
            "worst_day_inr": round(float(daily.min()), 2) if len(daily) else None,
            "share_of_loss_from_worst_5pct": round(float(worst.sum() / net[net < 0].sum()), 3) if len(net) and (net < 0).any() else None,
            "skew": round(float(pd.Series(net).skew()), 3) if len(net) >= 3 else None}


def correlated_losses(rt: pd.DataFrame) -> dict:
    """Do losses arrive together? Sessions where most round trips lost, and losses that overlapped in time."""
    if rt.empty:
        return {"sessions": 0}
    d = rt.assign(day=pd.to_datetime(rt["exit_ts"]).dt.strftime("%Y-%m-%d"))
    by = d.groupby("day")["net"].agg(lambda s: float((s < 0).mean()))
    n = d.groupby("day")["net"].size()
    many = by[(n >= 3) & (by >= 0.8)]
    return {"sessions": int(len(by)), "sessions_with_3plus_trades": int((n >= 3).sum()),
            "sessions_where_80pct_lost": int(len(many)), "days": [str(x) for x in many.index[:10]]}


def risk_of_ruin(daily: pd.Series, capital: float, loss_frac: float = 0.10, horizon: int = 60, draws: int = 2000,
                 block: int = 5, seed: int = SEED) -> dict:
    """Probability that the account falls `loss_frac` below its start within `horizon` sessions, by resampling the RECORDED
    daily P&L in blocks of `block` days (keeps short runs of bad days together). Assumes the future resembles the
    recorded days; with few recorded days it is reported as insufficient, not guessed."""
    x = daily.to_numpy(dtype=float)
    if len(x) < 10:
        return {"probability": None, "reason": f"only {len(x)} recorded sessions; at least 10 are needed", "sessions": int(len(x))}
    rng = np.random.default_rng(seed)
    hits = 0
    nb = -(-horizon // block)
    for _ in range(draws):
        starts = rng.integers(0, max(1, len(x) - block + 1), size=nb)
        path = np.concatenate([x[s:s + block] for s in starts])[:horizon]
        if (np.cumsum(path) <= -loss_frac * capital).any():
            hits += 1
    return {"probability": round(hits / draws, 4), "loss_frac": loss_frac, "horizon_sessions": horizon, "draws": draws,
            "sessions": int(len(x)), "method": f"block bootstrap of recorded daily P&L (blocks of {block})",
            "assumption": "future sessions resemble the recorded ones; regime changes are not modelled"}


def _ttest_below_zero(x: np.ndarray) -> dict:
    from scipy import stats
    if len(x) < 2 or np.std(x, ddof=1) == 0:
        return {"p": None, "upper95": None}
    t = stats.ttest_1samp(x, 0.0, alternative="less")
    se = np.std(x, ddof=1) / np.sqrt(len(x))
    return {"p": float(t.pvalue), "upper95": float(np.mean(x) + stats.t.ppf(0.95, len(x) - 1) * se)}


# ================================================================================================ the dossier
def check_strategy(rt_pro: pd.DataFrame, capital: float, crit: dict = FAILURE_CRITERIA) -> list[dict]:
    """Frozen strategy-level conditions on PROSPECTIVE round trips. Each condition: value, threshold, breached or undecided."""
    from nseql.screening.integrity import page_hinkley
    c = crit["strategy"]
    net = rt_pro["net"].to_numpy(dtype=float) if len(rt_pro) else np.array([])
    tt = _ttest_below_zero(net)
    ph = page_hinkley(net) if len(net) else {"alarm": False, "decided": False}
    cum = np.cumsum(net) if len(net) else np.array([0.0])
    dd = float((cum - np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]).min()) if len(net) else 0.0
    out = [
        {"id": "F1_losing", "text": c["F1_losing"]["text"], "value": tt["p"], "n": int(len(net)),
         "decided": len(net) >= c["F1_losing"]["min_trades"],
         "breached": bool(len(net) >= c["F1_losing"]["min_trades"] and tt["p"] is not None and tt["p"] < c["F1_losing"]["p"])},
        {"id": "F2_deteriorating", "text": c["F2_deteriorating"]["text"], "value": bool(ph.get("alarm")), "n": int(len(net)),
         "decided": len(net) >= c["F2_deteriorating"]["min_trades"],
         "breached": bool(len(net) >= c["F2_deteriorating"]["min_trades"] and ph.get("alarm"))},
        {"id": "F3_drawdown", "text": c["F3_drawdown"]["text"], "value": round(dd, 2), "threshold": -c["F3_drawdown"]["dd_frac"] * capital,
         "n": int(len(net)), "decided": True, "breached": bool(dd <= -c["F3_drawdown"]["dd_frac"] * capital)},
    ]
    x = crit["invalidation"]["X1_negative_edge"]
    out.append({"id": "X1_negative_edge", "text": x["text"], "value": None if tt["upper95"] is None else round(tt["upper95"], 2),
                "n": int(len(net)), "decided": len(net) >= x["min_trades"], "invalidation": True,
                "breached": bool(len(net) >= x["min_trades"] and tt["upper95"] is not None and tt["upper95"] < 0)})
    return out


def dossier(name: str, rt: pd.DataFrame, daily: pd.Series, *, capital: float, frozen_at: str | None, context: dict) -> dict:
    """The five questions for one methodology. `rt`: its round trips (integrity.round_trips columns); `daily`: its net P&L
    per session (rupees); `context`: what the caller knows about how the evidence was produced (data quality, configs tried,
    synthetic or real, bias audit lines). Every number comes from these records."""
    rt = rt.sort_values("exit_ts") if len(rt) else rt
    pro = rt[rt["entry_ts"] >= frozen_at] if (frozen_at and len(rt)) else rt.iloc[0:0]
    net = rt["net"] if len(rt) else pd.Series(dtype=float)
    misleading = []
    if context.get("synthetic"):
        misleading.append({"risk": "synthetic data", "detail": "these results come from made-up prices and say nothing about real markets"})
    if len(rt) < 30:
        misleading.append({"risk": "small sample", "detail": f"{len(rt)} round trips; under 30 nothing can be decided"})
    if context.get("configs_tried"):
        misleading.append({"risk": "selection / multiple testing", "detail": f"{context['configs_tried']:,} configurations were tried; the best "
                           "of many looks good by chance, so per-configuration results need FDR control (integrity uses Benjamini-Hochberg)"})
    if context.get("catch_up_share") is not None and context["catch_up_share"] > 0.1:
        misleading.append({"risk": "data quality", "detail": f"{context['catch_up_share']:.0%} of recorded minutes were catch-up (late data); "
                           "results on those days reflect the feed as much as the method"})
    if context.get("refused_candles"):
        misleading.append({"risk": "contaminated candles", "detail": f"{context['refused_candles']} candles were refused as suspicious; trades "
                           "recorded before the check existed (30 Nov) were filled on bad candles"})
    if len(rt) and context.get("charges_share") is not None:
        misleading.append({"risk": "execution realism", "detail": f"charges were {context['charges_share']:.0%} of gross losses; fills are simulated "
                           "at the next candle's open with modelled spread and impact, not real queue position"})
    for b in context.get("bias_audit", []):
        if b.get("status") in ("detected", "not measurable yet"):
            misleading.append({"risk": b["bias"].lower(), "detail": f"bias audit: {b['status']} ({b.get('evidence', '')})"})
    if not frozen_at:
        misleading.append({"risk": "no prospective test", "detail": "failure criteria not frozen yet: every result so far is in-sample"})
    worst = (daily.sort_values().head(5) if len(daily) else pd.Series(dtype=float))
    by_symbol = (rt.groupby("symbol")["net"].agg(["sum", "count"]).sort_values("sum").head(5) if len(rt) else pd.DataFrame())
    regimes = (rt.dropna(subset=["regime"]).groupby("regime")["net"].agg(["sum", "count", lambda s: float((s > 0).mean())])
               if len(rt) and "regime" in rt and rt["regime"].notna().any() else pd.DataFrame())
    return {
        "methodology": name, "version": VERSION, "round_trips": int(len(rt)), "sessions": int(len(daily)),
        "net_inr": round(float(net.sum()), 2) if len(net) else 0.0,
        "prospective_round_trips": int(len(pro)), "criteria_frozen_at": frozen_at,
        "q1_misleading": misleading,
        "q2_where_it_loses": {
            "worst_sessions": [{"day": str(d)[:10], "net_inr": round(float(v), 2)} for d, v in worst.items()],
            "losing_periods": losing_periods(daily),
            "streaks": streaks(net) if len(net) else None,
            "heatmap_weekday_hour": heatmap(rt),
            "worst_symbols": [{"symbol": s, "net_inr": round(float(r["sum"]), 2), "round_trips": int(r["count"])} for s, r in by_symbol.iterrows()],
            "regimes": [{"regime": k, "net_inr": round(float(r.iloc[0]), 2), "round_trips": int(r.iloc[1]), "win_rate": round(float(r.iloc[2]), 3)}
                        for k, r in regimes.iterrows()],
            "tails": tails(rt, daily), "correlated_losses": correlated_losses(rt),
            "risk_of_ruin": risk_of_ruin(daily, capital),
        },
        "q3_stop_conditions": check_strategy(pro, capital),
        "q4_restart_evidence": FAILURE_CRITERIA["recovery"],
        "q5_invalidation": FAILURE_CRITERIA["invalidation"]["X1_negative_edge"]["text"],
        "evidence": context.get("evidence_label", "recorded paper trades"),
    }


# ================================================================================================ halts and recovery
LEVELS = ("strategy", "portfolio", "system")


def state(ledger) -> dict:
    """Current suspensions, derived from the ledger (append-only): a suspension stays until a resumption entry for it."""
    open_: dict[str, dict] = {}
    invalid: dict[str, dict] = {}
    for e in ledger.entries():
        k, b = e["kind"], e["body"]
        if k == "failure_suspension":
            open_.setdefault(f"{b['level']}:{b['target']}", {**b, "since": e["at"], "seq": e["seq"]})
        elif k == "failure_resumption":
            open_.pop(f"{b['level']}:{b['target']}", None)
        elif k == "failure_invalidation":
            invalid[b["target"]] = {**b, "since": e["at"]}
    return {"suspended": list(open_.values()), "invalidated": list(invalid.values())}


def suspend(ledger, level: str, target: str, condition: str, detail: str) -> dict | None:
    """Record a suspension (idempotent: an open suspension of the same level and target is not duplicated)."""
    if level not in LEVELS:
        raise ValueError(level)
    if any(s["level"] == level and s["target"] == target for s in state(ledger)["suspended"]):
        return None
    body = {"level": level, "target": target, "condition": condition, "detail": detail, "criteria_version": VERSION}
    ledger.append("failure_suspension", f"{level}:{target}", body)
    return body


def invalidate(ledger, target: str, detail: str) -> None:
    if target not in {i["target"] for i in state(ledger)["invalidated"]}:
        ledger.append("failure_invalidation", target, {"target": target, "detail": detail, "criteria_version": VERSION})


def recovery_data(dq: dict | None, suspended_at: str) -> dict:
    """Require a processed minute after the halt before the feed can count as recovered."""
    if not dq or not dq.get("minutes") or not dq.get("last_processed"):
        return {}
    # Both the ledger and the cycle store use local ISO timestamps.
    if dq["last_processed"][:19].replace(" ", "T") <= suspended_at[:19].replace(" ", "T"):
        return {}
    return {"refused_suspect": dq.get("suspect", 1), "catch_up_share": dq["catch_up"] / dq["minutes"]}


def recovery_check(level: str, target: str, *, suspended_at: str, data: dict, reconciliation: dict, revalidations: list[dict],
                   integrity_active: list) -> list[dict]:
    """The checklist that must pass before a resumption. Time passing is not on it."""
    reval = [r for r in revalidations if r["target"] == target and r["at"] > suspended_at and r.get("passed")]
    checks = [
        {"check": "data integrity restored", "passed": bool(data.get("refused_suspect", 1) == 0 and data.get("catch_up_share", 1) < 0.20),
         "detail": f"last session: {data.get('refused_suspect', '?')} suspicious candles, {data.get('catch_up_share', 1):.0%} catch-up"
         if isinstance(data.get("catch_up_share"), (int, float)) else "no processed session data after the halt"},
        {"check": "financial reconciliation", "passed": bool(reconciliation.get("ok")), "detail": reconciliation.get("detail", "")},
        {"check": "revalidation after the suspension",
         "passed": bool(reval) if level == "strategy" else not integrity_active,
         "detail": (f"{len(reval)} passed re-check(s) recorded after {suspended_at[:16]}" if level == "strategy" else
                    f"{len(integrity_active)} active integrity trigger(s)")},
    ]
    return checks


def resume(ledger, level: str, target: str, *, operator: str, reason: str, checks: list[dict], invalidated: bool = False) -> dict:
    """Resume only with every check passed and an operator's name and reason. An invalidated methodology never resumes."""
    if invalidated:
        raise PermissionError(f"{target} is invalidated; a successor must be registered as a new methodology")
    if not operator or not reason:
        raise PermissionError("an operator and a reason are required to resume")
    failed = [c["check"] for c in checks if not c["passed"]]
    if failed:
        raise PermissionError("recovery checks not passed: " + ", ".join(failed))
    body = {"level": level, "target": target, "operator": operator, "reason": reason, "checks": checks}
    ledger.append("failure_resumption", f"{level}:{target}", body)
    return body


# ================================================================================================ evaluation of an account
def _families(account) -> dict[str, str]:
    from nseql.screening.integrity import _ro
    con = _ro(account)
    try:
        return {r[0]: r[1] for r in con.execute("SELECT id, family FROM configs")}
    finally:
        con.close()


def _loss_limit_days(account) -> list[str]:
    """Sessions on which the daily loss limit halted new entries (recorded per minute in cycles.halted)."""
    from nseql.screening.integrity import _ro
    con = _ro(account)
    try:
        return [r[0] for r in con.execute("SELECT DISTINCT substr(minute,1,10) FROM cycles WHERE halted = 1 AND mode != 'warmup' ORDER BY 1")]
    except Exception:  # noqa: BLE001 - older ledgers have no halted column
        return []
    finally:
        con.close()


def _sessions(account) -> list[str]:
    from nseql.screening.integrity import _ro
    con = _ro(account)
    try:
        return [r[0] for r in con.execute("SELECT DISTINCT substr(minute,1,10) FROM cycles WHERE status='processed' AND mode != 'warmup' ORDER BY 1")]
    finally:
        con.close()


def evaluate(account, ledger, *, integrity_report: dict | None = None, data_quality: dict | None = None, capital: float | None = None,
             apply: bool = True, context: dict | None = None) -> dict:
    """Dossiers for the whole account and each rule family, then the frozen conditions at all three levels.
    apply=True records new suspensions / invalidations in the ledger (evaluation role). It never lifts one."""
    from nseql.screening import integrity as I
    crit = freeze(ledger) if apply else (ledger.entries("failure_criteria")[-1]["body"] if ledger.entries("failure_criteria") else None)
    frozen_at = crit["frozen_at"] if crit else None
    m = I._meta(account)
    capital = float(capital or m.get("start_cash") or m.get("capital") or 100000)
    rt = I.round_trips(account)
    fam = _families(account)
    rt = rt.assign(family=rt["config_id"].map(fam).fillna("unknown")) if len(rt) else rt.assign(family=pd.Series(dtype=str))
    day = lambda d: pd.to_datetime(d["exit_ts"]).dt.strftime("%Y-%m-%d")
    daily_all = (rt.assign(day=day(rt)).groupby("day")["net"].sum() if len(rt) else pd.Series(dtype=float))
    ctx = dict(context or {})
    if data_quality:
        ctx.setdefault("catch_up_share", data_quality["catch_up"] / max(data_quality["minutes"], 1) if data_quality.get("minutes") else None)
        ctx.setdefault("refused_candles", data_quality.get("suspect"))
    if len(rt):
        gross_loss = float(-(rt["net"] + rt["charges"])[rt["net"] + rt["charges"] < 0].sum())
        ctx.setdefault("charges_share", float(rt["charges"].sum()) / gross_loss if gross_loss > 0 else None)
    if integrity_report:
        ctx.setdefault("bias_audit", integrity_report.get("bias_audit", []))
    dossiers = [dossier("whole account", rt, daily_all, capital=capital, frozen_at=frozen_at, context=ctx)]
    for f_, g in (rt.groupby("family") if len(rt) else []):
        dossiers.append(dossier(f_, g, g.assign(day=day(g)).groupby("day")["net"].sum(), capital=capital, frozen_at=frozen_at,
                                context={k: v for k, v in ctx.items() if k != "bias_audit"}))
    # ---------------- level 1: strategy (rule family)
    new = []
    for d in dossiers[1:]:
        for c in d["q3_stop_conditions"]:
            if not c["breached"]:
                continue
            if c.get("invalidation"):
                if apply:
                    invalidate(ledger, d["methodology"], f"{c['id']}: upper 95% bound {c['value']} after {c['n']} round trips")
            if apply and suspend(ledger, "strategy", d["methodology"], c["id"], f"{c['text']} (value {c['value']}, {c['n']} prospective round trips)"):
                new.append(("strategy", d["methodology"], c["id"]))
    # ---------------- level 2: portfolio
    pcrit = FAILURE_CRITERIA["portfolio"]
    dd = I._peak_drawdown(account)
    sess = _sessions(account)
    recent = set(sess[-pcrit["P2_repeated_loss_limit"]["window"]:])
    hits = [d_ for d_ in _loss_limit_days(account) if d_ in recent and (not frozen_at or d_ > frozen_at[:10])]   # prospective sessions
    active = {t["rule"] for t in (integrity_report or {}).get("suspension", {}).get("active", [])}
    portfolio = [
        {"id": "P1_drawdown", "text": pcrit["P1_drawdown"]["text"], "value": None if dd is None else round(dd, 4),
         "breached": bool(dd is not None and dd <= -pcrit["P1_drawdown"]["dd_frac"])},
        {"id": "P2_repeated_loss_limit", "text": pcrit["P2_repeated_loss_limit"]["text"], "value": len(hits), "days": hits,
         "breached": len(hits) >= pcrit["P2_repeated_loss_limit"]["hits"]},
        {"id": "P3_deterioration", "text": pcrit["P3_deterioration"]["text"], "value": "S4" in active, "breached": "S4" in active},
    ]
    # ---------------- level 3: system
    scrit = FAILURE_CRITERIA["system"]["E4_data_integrity"]
    cu = (data_quality or {}).get("catch_up", 0) / max((data_quality or {}).get("minutes", 0) or 1, 1)
    refused = (data_quality or {}).get("suspect", 0) or 0
    system = [{"id": "E1_lookahead", "text": FAILURE_CRITERIA["system"]["E1_lookahead"]["text"], "breached": "S1" in active},
              {"id": "E2_ledger", "text": FAILURE_CRITERIA["system"]["E2_ledger"]["text"], "breached": "S2" in active},
              {"id": "E3_financial_record", "text": FAILURE_CRITERIA["system"]["E3_financial_record"]["text"], "breached": "S5" in active},
              {"id": "E4_data_integrity", "text": scrit["text"], "value": {"catch_up_share": round(cu, 3), "refused": refused,
                         "session": (data_quality or {}).get("day"), "minutes": (data_quality or {}).get("minutes"),
                         "catch_up": (data_quality or {}).get("catch_up"),
                         "of_which_outage_backlog": (data_quality or {}).get("outage_backlog"), "of_which_late_data": (data_quality or {}).get("late_data")},
               "session": (data_quality or {}).get("day"),
               "breached": bool(data_quality) and bool(frozen_at) and (data_quality or {}).get("day", "") > frozen_at[:10]   # prospective only
               and (cu > scrit["catch_up_share"] or refused > scrit["refused"])}]
    if apply:
        for lvl, rows in (("portfolio", portfolio), ("system", system)):
            for c in rows:
                if c["breached"] and suspend(ledger, lvl, "account", c["id"], f"{c['text']} (value {c.get('value')})"):
                    new.append((lvl, "account", c["id"]))
    st = state(ledger)
    return {"version": VERSION, "criteria_hash": crit["hash"] if crit else None, "criteria_frozen_at": frozen_at, "dossiers": dossiers,
            "portfolio": portfolio, "system": system, "suspended": st["suspended"], "invalidated": st["invalidated"],
            "new_suspensions": new, "evidence": ctx.get("evidence_label", "recorded paper trades of the live account")}


def apply_to_executor(x, reg, st: dict) -> int:
    """Strategy suspensions -> the executor's per-configuration entry block (exits untouched). Returns blocked configs."""
    from nseql.screening.registry import FAMILIES
    fams = {s["target"]: s for s in st["suspended"] if s["level"] == "strategy"}
    fams.update({i["target"]: {"condition": "invalidated"} for i in st["invalidated"]})
    if not fams:
        x.suspended = None
        return 0
    names = [FAMILIES[int(f)] for f in reg.fam]
    x.suspended = {i: f"{n}: {fams[n]['condition']}" for i, n in enumerate(names) if n in fams}
    return len(x.suspended)
