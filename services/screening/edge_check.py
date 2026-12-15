"""Walk-forward paper comparison on stored NSE minute bars. No broker or order routing.

An independent control continues to take the original ranked signals, even when the
candidate holds cash. At each open it can lend the candidate evidence only from earlier
completed sessions. Both use the same intraday universe, capital and execution costs.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
from collections import Counter, deque
from contextlib import ExitStack, closing
from dataclasses import asdict, fields, replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from nseql.instruments.calendar import TradingCalendar
from nseql.instruments.rules import BrokerageProfile, ChargeSchedule
from nseql.screening import contest as C
from nseql.screening import history_validation as H
from nseql.screening.engine import ScreeningEngine
from nseql.screening.execution import EXECUTION_VERSION, ExecConfig, Executor, PortfolioRules
from nseql.screening.registry import FAMILIES, TF_NAMES, build
from nseql.screening.store import ScreeningStore

VERSION = "prior-sessions-1"
WINDOW = 60
MIN_TRIPS = 20
MIN_ACTIVE_DAYS = 8
EXIT_MINUTE = 355  # 15:10 decision leaves room for adverse delay before the closing auction
COLUMNS = ("open", "high", "low", "close", "volume")


class History:
    """One observation per family/timeframe and session, even for correlated entries."""
    def __init__(self):
        self.days = deque(maxlen=WINDOW)

    def append(self, day, counts, sums):
        if self.days and day <= self.days[-1][0]:
            raise ValueError("history must advance by session")
        self.days.append((day, counts.copy(), sums.copy()))

    def prior(self, day):
        if not self.days:
            return {}
        if day <= self.days[-1][0]:
            raise ValueError("the current or a later session cannot set today's allocation")
        n = np.stack([d[1] for d in self.days])
        totals = np.stack([d[2] for d in self.days])
        result = {}
        for group in np.flatnonzero(n.sum(axis=0) >= MIN_TRIPS):
            active = n[:, group] > 0
            if active.sum() < MIN_ACTIVE_DAYS:
                continue
            means = totals[active, group] / n[active, group]
            # An outlier resistance check, not a confidence interval. Zero means abstain.
            robust = float((means.sum() - means.max()) / (len(means) - 1))
            if math.isfinite(robust) and robust > 0:
                result[int(group)] = robust
        return result


class FilteredExecutor(Executor):
    """Only research BUY ranking changes. All sizing, cash, stop and kill controls remain in Executor."""
    prior: dict[int, float]

    def _rank(self, b, px, q0, est, held_sym, lim):
        mu = est["mu"].copy()
        mu[b] = [self.prior.get(int(g), 0.0) for g in self.group[b]]
        # Never rescue an established losing configuration with a stronger group result.
        known = b[self.alloc.ev_n[b] >= self.alloc.cfg.min_trades]
        mu[known] = np.minimum(mu[known], est["mu"][known])
        order, info = super()._rank(b, px, q0, {**est, "mu": mu}, held_sym, lim)
        for i, item in info.items():
            edge = self.prior.get(int(self.group[i]), 0.0)
            if not math.isfinite(edge) or edge <= 0:
                item["why"] = "no positive prior-session evidence"
            elif not math.isfinite(item["score"]) or item["score"] <= 0:
                item["why"] = "no margin after impact and portfolio penalties"
            elif not item["why"]:
                item["explain"] = (f"prior-session group edge {edge * 10000:.2f} bps, "
                                   f"adjusted score {item['score']:.2f} bps")
        return order, info


def intraday(symbols):
    r = build(symbols)
    mask = r.intraday
    cols = {f.name: getattr(r, f.name)[mask] for f in fields(r) if isinstance(getattr(r, f.name), np.ndarray)}
    return replace(r, **cols, params=[p for p, keep in zip(r.params, mask) if keep])


def make_engine(reg, capital, cfg, filtered=False):
    rules = PortfolioRules.live(capital)
    eng = ScreeningEngine(reg, cfg, rules)
    eng.square_off_minute = EXIT_MINUTE
    eng._charges = ChargeSchedule(brokerage=BrokerageProfile.angel_equity())
    if filtered:
        eng.x = FilteredExecutor(eng, cfg, rules)
        eng.x.prior = {}
    eng.x.recovery_execution = True
    return eng


def _day(eng, stream, calendar, trade, log=None):
    """Feed end-stamped bars one at a time. No precomputed signals or same-bar fills."""
    x = eng.x
    opening, start_cash = x.equity(), x.cash
    prev_n, prev_sum = x.alloc.ev_n.copy(), x.alloc.ev_sum.copy()
    fees = closed = wins = gains = losses = buys = refused = 0
    slip = 0.0
    for ts, syms, cols in stream:
        x.continuous_fill_symbols = calendar.paper_continuous_symbols(ts, eng.reg.symbols)
        r = eng.step(ts, syms, *cols, allow_orders=trade, block_reason="indicator warm-up")
        for o in r.orders:
            if o["side"] == "BUY" and trade:
                buys += int(o["status"] == "pending")
                refused += int(o["status"] == "rejected")
        for f in r.fills:
            i = f["config"]
            symbol = eng.reg.symbols[eng.reg.sym[i]]
            fees += f["charges_paise"]
            slip += abs(f["price"] - cols[0][syms.index(symbol)]) * f["qty"]
            if log is not None:
                log.write(json.dumps({**f, "ts": ts.isoformat(), "symbol": symbol,
                                      "config_id": str(eng.reg.ids[i])}, default=str) + "\n")
        for d in r.done:
            if d["side"] == "SELL" and d["status"] == "filled":
                net = int(d["realized_paise"])
                closed += 1
                wins += int(net > 0)
                gains += max(net, 0)
                losses += max(-net, 0)
    end = x.equity()
    if opening <= 0 or end <= 0:
        raise ValueError("nonpositive equity; stop the replay")
    if not eng.qty.any() and not eng.pend.any() and opening == start_cash and end - opening != gains - losses:
        raise RuntimeError("cash and net round trips do not reconcile")
    group_sum = lambda arr: np.bincount(x.group, weights=arr, minlength=x.alloc.n_groups)
    return ({"opening": opening / 100, "equity": end / 100, "return": end / opening - 1,
             "charges": fees / 100, "slippage": round(float(slip), 2), "closed": closed, "wins": wins,
             "gains": gains / 100, "losses": losses / 100, "buys": buys, "refused": refused,
             "unfinished": bool(eng.qty.any() or eng.pend.any())},
            group_sum(x.alloc.ev_n - prev_n), group_sum(x.alloc.ev_sum - prev_sum))


def _prepared(store, frames, day):
    bars = [b for _, rows in H._day_stream(frames, day) for b in rows]
    result = store.add_events(bars, processed_upto=None, source="offline comparison")
    if result["conflict"] or result["duplicate"]:
        raise ValueError(f"duplicate symbol-minute on {day}")
    stream = []
    for t in store.pending_minutes(day + "T09:15:00", day + "T15:30:00"):
        rows = store.bars_at(t)
        stream.append((pd.Timestamp(t), [r["symbol"] for r in rows],
                       [[float(r[k]) for r in rows] for k in COLUMNS]))
    counts = Counter(s for _, syms, _ in stream for s in syms)
    complete = (all(counts[s] >= 0.9 * 375 for s in frames) and len(stream) >= math.ceil(0.9 * 375) and stream[-1][0].strftime("%H:%M") == "15:30"
                and result["accepted"] >= 0.9 * 375 * len(frames)
                and len(stream[-1][1]) == len(frames))
    return stream, {"complete": complete, "minutes": len(stream), "bars": result["accepted"],
                    "quarantined": result["quarantined"]}


def summary(rows):
    if not rows:
        raise ValueError("empty evaluation period")
    curve = np.array([rows[0]["opening"]] + [r["equity"] for r in rows])
    net = float(curve[-1] - curve[0])
    total = lambda k: sum(r[k] for r in rows)
    losses, closed = total("losses"), total("closed")
    return {"net_inr": round(net, 2), "return": float(curve[-1] / curve[0] - 1),
            "close_drawdown": float((curve / np.maximum.accumulate(curve) - 1).min()),
            "closed": closed, "win_rate": total("wins") / closed if closed else None,
            "profit_factor": round(total("gains") / losses, 4) if losses else None,
            "charges_inr": round(total("charges"), 2), "slippage_inr": round(total("slippage"), 2),
            "unfinished_days": total("unfinished"), "cash_days": sum(not r["buys"] and not r["closed"] and
                                                                     not r["unfinished"] for r in rows)}


def assess(rows, kind, missing_sessions=()):
    series = {name: [r[name] for r in rows] for name in ("control", "candidate", "stress")}
    stats = {name: summary(values) for name, values in series.items()}
    returns = {name: np.array([r["return"] for r in values]) for name, values in series.items()}
    delta = C.block_bootstrap(returns["candidate"] - returns["control"])
    cash = C.block_bootstrap(returns["candidate"])
    stress = C.block_bootstrap(returns["stress"])
    bad_days = [r["day"] for r in rows if not r["coverage"]["complete"]]
    cand = stats["candidate"]
    checks = {
        "verified historical dataset": kind == "historical replay",
        "enough sessions": len(rows) >= C.MIN_SESSIONS,
        "enough closed trades": cand["closed"] >= C.MIN_TRADES,
        "coverage and flat closes": not missing_sessions and not bad_days and not any(x["unfinished_days"] for x in stats.values()),
        "positive net result": cand["net_inr"] > 0,
        "above cash": cash["low"] > 0,
        "above ranked control": delta["low"] > 0,
        "no worse closing drawdown": cand["close_drawdown"] >= stats["control"]["close_drawdown"],
        "survives adverse execution": stats["stress"]["net_inr"] > 0 and stress["low"] > 0,
    }
    failures = [key for key, ok in checks.items() if not ok]
    return {"status": "insufficient evidence" if failures else "eligible for independent forward paper testing",
            "failed_checks": failures, "sessions": len(rows), "incomplete_days": bad_days,
            "missing_calendar_days": list(missing_sessions),
            "from": rows[0]["day"], "to": rows[-1]["day"], "accounts": stats,
            "mean_daily_intervals": {"candidate_minus_control": delta, "candidate_minus_cash": cash,
                                     "stress_minus_cash": stress},
            "note": "Historical diagnostic only. Cash earns zero. No live approval or claim of future returns."}


def _frames_from_ledger(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        f = pd.read_sql_query("SELECT symbol,ts,open,high,low,close,volume FROM events WHERE late=0 ORDER BY ts,symbol", db)
    f["ts"] = pd.to_datetime(f.ts)
    return {s: frame.reset_index(drop=True) for s, frame in f.groupby("symbol")}


def evaluate(frames, root, cut, kind, capital=100_000.0, source=None, calendar=None):
    """A fresh paper run. The control trains continuously; evaluation starts with new capital."""
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("capital must be finite and positive")
    calendar = calendar or TradingCalendar()
    frames = {s: f for s, f in sorted(frames.items()) if not s.upper().startswith(("NIFTY", "INDIAVIX", "INDIA VIX"))}
    if not frames:
        raise ValueError("no NSE equity minute bars")
    for sym, df in frames.items():
        ts = df.ts
        if (ts.isna().any() or ts.dt.tz is not None or (ts != ts.dt.floor("min")).any()
                or ts.duplicated().any() or not ts.is_monotonic_increasing):
            raise ValueError(f"{sym}: expected unique chronological minute closes in local exchange time")
    days = sorted({str(d)[:10] for f in frames.values() for d in f.ts.dt.normalize().unique()})
    train, test = [d for d in days if d < cut], [d for d in days if d >= cut]
    if len(train) <= H.WARMUP or not test:
        raise ValueError(f"need at least {H.WARMUP + 1} earlier sessions and one evaluation session")
    # Freeze the universe before the evaluation. A symbol first seen during evaluation cannot
    # alter the rank or coverage of an earlier decision.
    frames = {s: df for s, df in frames.items() if len(df) and df.ts.iloc[0] < pd.Timestamp(cut)}
    if not frames:
        raise ValueError("no training symbols")
    missing = [d.date().isoformat() for d in pd.date_range(cut, test[-1])
               if calendar.is_session(d.date()) and d.date().isoformat() not in test]
    reg = intraday(list(frames))
    normal = ExecConfig()
    stress = replace(normal, delay_bars=normal.delay_bars + 1, half_spread_bps=2 * normal.half_spread_bps,
                     impact_bps=2 * normal.impact_bps)
    spec = {"version": VERSION, "code": C.code_version(), "kind": kind, "source": source,
            "execution_version": EXECUTION_VERSION, "capital_inr": capital, "symbols": list(frames),
            "train": train, "evaluation": test, "warmup": H.WARMUP, "rules": PortfolioRules.live(capital).to_dict(),
            "sessions_in_window": WINDOW, "min_trips": MIN_TRIPS, "min_active_days": MIN_ACTIVE_DAYS,
            "exit_minute": EXIT_MINUTE, "brokerage": asdict(BrokerageProfile.angel_equity()),
            "normal": normal.to_dict(), "stress": stress.to_dict(), "bootstrap": C.BOOTSTRAP,
            "min_sessions": C.MIN_SESSIONS, "min_trades": C.MIN_TRADES, "calendar": calendar.source}
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    (root / "manifest.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    history, rows = History(), []
    # Training has its own account. Reset both cash and positions for the evaluation, replaying
    # only the last warm-up sessions to build identical indicators for all three accounts.
    with ExitStack() as stack:
        temp = stack.enter_context(tempfile.TemporaryDirectory(dir=root))
        store = ScreeningStore(Path(temp) / "bars.sqlite")
        stack.callback(store.db.close)
        train_engine = make_engine(reg, capital, normal)
        warm = deque(maxlen=H.WARMUP)
        for k, day in enumerate(train):
            stream, quality = _prepared(store, frames, day)
            warm.append(stream)
            flat = not train_engine.qty.any() and not train_engine.pend.any()
            r, n, sums = _day(train_engine, stream, calendar, k >= H.WARMUP)
            if not (flat and quality["complete"] and not r["unfinished"]):
                n.fill(0)
                sums.fill(0)
            history.append(day, n, sums)
        engines = {"control": make_engine(reg, capital, normal), "candidate": make_engine(reg, capital, normal, True),
                   "stress": make_engine(reg, capital, stress, True)}
        logs = {k: stack.enter_context((root / f"{k}.jsonl").open("x", encoding="utf-8")) for k in engines}
        for stream in warm:
            for eng in engines.values():
                _day(eng, stream, calendar, False)
        for day in test:
            prior = history.prior(day)
            stream, quality = _prepared(store, frames, day)
            record = {"day": day, "coverage": quality,
                      "prior_bps": {FAMILIES[g // 16] + "/" + TF_NAMES[g % 16]: round(1e4 * v, 3) for g, v in prior.items()}}
            for key, eng in engines.items():
                if key != "control":
                    eng.x.prior = prior
                r, n, sums = _day(eng, stream, calendar, True, logs[key])
                record[key] = r
                if key == "control":
                    observations = (n, sums)
            if (not quality["complete"] or record["control"]["unfinished"]
                    or (rows and rows[-1]["control"]["unfinished"])):
                for arr in observations:
                    arr.fill(0)
            history.append(day, *observations)
            rows.append(record)
    report = {"kind": kind, "manifest_sha256": C.sha(spec), **assess(rows, kind, missing), "daily": rows}
    (root / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    return report


def main(argv=None):
    from nseql.config import get_settings
    from nseql.data.store import Dataset
    from nseql.screening.synthetic import minute_stream

    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dataset", default=H.DATASET)
    mode.add_argument("--ledger", type=Path, help="read-only screening.sqlite, requires --from-day")
    mode.add_argument("--fixture", action="store_true", help="short synthetic smoke test only")
    p.add_argument("--from-day", help="first evaluation session (YYYY-MM-DD), required for a ledger")
    p.add_argument("--capital", type=float, default=100_000.0)
    p.add_argument("--out", type=Path, help="new output directory")
    args = p.parse_args(argv)
    settings = get_settings()
    root = args.out or settings.experiments_dir / "edge_check" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    cut = args.from_day
    if cut:
        from datetime import date
        cut = date.fromisoformat(cut).isoformat()
    if args.fixture:
        days = pd.bdate_range("2026-01-05", periods=10).strftime("%Y-%m-%d").tolist()
        demo = minute_stream(3, days, missing=0, seed=42)
        bars = pd.DataFrame([b for _, batch in demo for b in batch])
        frames = {s: f for s, f in bars.groupby("symbol")}
        kind, source, cut = "SYNTHETIC smoke test", "minute_stream seed 42", cut or days[-3]
    elif args.ledger:
        if not cut:
            p.error("--ledger needs --from-day")
        frames = _frames_from_ledger(args.ledger)
        kind, source = "stored ledger replay, provenance unverified", args.ledger.name
    else:
        ds = Dataset(settings.data_dir / args.dataset)
        if not ds.content_hash or not ds.manifest.files or ds.verify():
            raise ValueError("dataset integrity check failed")
        frames = H._frames(ds)
        kind = "SYNTHETIC dataset" if ds.synthetic else "historical replay"
        source = {"id": ds.id, "hash": ds.content_hash}
        if not cut:
            sessions = sorted({str(t)[:10] for f in frames.values() for t in f.ts.dt.normalize().unique()})
            protocol = H.protocol(settings.experiments_dir, ds.id, sessions)
            cut = protocol["holdout_from"]
            frames = {s: f[f.ts < pd.Timestamp(protocol["contaminated_from"])] for s, f in frames.items()}
        elif not ds.synthetic:
            kind = "user-selected historical replay"
    cal_path = settings.experiments_dir / "holidays.json"
    cal = TradingCalendar.from_file(cal_path) if cal_path.exists() else TradingCalendar()
    report = evaluate(frames, root, cut, kind, args.capital, source, cal)
    print(json.dumps({k: v for k, v in report.items() if k != "daily"}, indent=2))
    print(root / "report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
