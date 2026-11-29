"""Independent implementation verifier (phase "Autonomous edge discovery", 2026-11-29).

Code that runs is not code that is right. A generated strategy passes only if what it TRADES matches an independent
reference reading of the same rules:
  1. Reference implementation: a separate vectorised pandas interpreter of the spec (its own Wilder RSI, SMA, lags), not
     the code generator and not the incremental indicator library the generated code uses.
  2. Indicator check: the reference RSI reproduces a hand-calculated example.
  3. Entry/exit parity: every entry the sandboxed backtest made (next-session open after a signal) is a reference signal
     day, and every reference signal while flat produced an entry. Slots never bind in the verification run.
  4. Timestamp and causality: entries fill strictly after the signal bar (next session).
  5. Future-data perturbation: changing every bar after day T changes no reference signal at or before T.
The generated code itself only ever runs inside the sandbox (via the Evaluator).
"""
from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pandas as pd

from nseql.contracts.spec import LAG_CALLS, StrategySpec


# ------------------------------------------------------------------ reference indicators (independent implementations)
def ref_rsi(close: pd.Series, n: int) -> pd.Series:
    """Wilder RSI: seed with the simple mean of the first n changes, then recursive smoothing (alpha = 1/n)."""
    d = close.diff()
    up, dn = d.clip(lower=0), (-d).clip(lower=0)
    au, ad = np.full(len(close), np.nan), np.full(len(close), np.nan)
    if len(close) > n:
        au[n], ad[n] = up.iloc[1:n + 1].mean(), dn.iloc[1:n + 1].mean()
        for i in range(n + 1, len(close)):
            au[i] = (au[i - 1] * (n - 1) + up.iloc[i]) / n
            ad[i] = (ad[i - 1] * (n - 1) + dn.iloc[i]) / n
    rs = pd.Series(au, index=close.index) / pd.Series(ad, index=close.index)
    out = 100 - 100 / (1 + rs)
    return out.where(pd.Series(ad, index=close.index) != 0, 100.0).where(~np.isnan(au))


REF_FN = {
    "rsi": lambda s, n, df: ref_rsi(s, n),
    "sma": lambda s, n, df: s.rolling(n).mean(),
    "ema": lambda s, n, df: s.ewm(span=n, adjust=False).mean(),
    "stdev": lambda s, n, df: s.rolling(n).std(ddof=0),
    "roc": lambda s, n, df: s / s.shift(n) - 1,
    "highest": lambda s, n, df: s.rolling(n).max(),
    "lowest": lambda s, n, df: s.rolling(n).min(),
}


def _eval(expr: str, cols: dict[str, pd.Series], params: dict) -> pd.Series:
    tree = ast.parse(expr, mode="eval")

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.BoolOp):
            vals = [ev(v).fillna(False).astype(bool) for v in n.values]
            out = vals[0]
            for v in vals[1:]:
                out = (out & v) if isinstance(n.op, ast.And) else (out | v)
            return out
        if isinstance(n, ast.UnaryOp):
            v = ev(n.operand)
            return ~v.fillna(False).astype(bool) if isinstance(n.op, ast.Not) else -v
        if isinstance(n, ast.BinOp):
            a, b = ev(n.left), ev(n.right)
            return {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Div: lambda: a / b}[type(n.op)]()
        if isinstance(n, ast.Compare):
            a, b = ev(n.left), ev(n.comparators[0])
            op = type(n.ops[0])
            r = {ast.Lt: a < b, ast.LtE: a <= b, ast.Gt: a > b, ast.GtE: a >= b, ast.Eq: a == b, ast.NotEq: a != b}[op]
            return r & a.notna() & (b.notna() if isinstance(b, pd.Series) else True)
        if isinstance(n, ast.Call):
            name = n.func.id
            if name in LAG_CALLS:
                return cols[n.args[0].id].shift(LAG_CALLS[name])
            args = [ev(a) for a in n.args]
            if name == "abs":
                return args[0].abs()
            return (pd.concat(args, axis=1).min(axis=1) if name == "min" else pd.concat(args, axis=1).max(axis=1))
        if isinstance(n, ast.Name):
            return cols[n.id] if n.id in cols else pd.Series(float(params[n.id]), index=next(iter(cols.values())).index)
        if isinstance(n, ast.Constant):
            return pd.Series(float(n.value), index=next(iter(cols.values())).index)
        raise ValueError(f"unsupported node {type(n).__name__}")
    return ev(tree)


def reference_signals(spec: StrategySpec, bars: pd.DataFrame, params: dict | None = None) -> pd.DataFrame:
    """Entry/exit booleans per bar for one symbol, from the rules alone."""
    p = {**spec.params, **(params or {})}
    b = bars.sort_values("ts").reset_index(drop=True)
    cols = {k: b[k].astype(float) for k in ("open", "high", "low", "close", "volume")}
    for f in spec.features:
        n = int(p[f.n]) if isinstance(f.n, str) else int(f.n)
        if f.fn == "atr":
            tr = pd.concat([b.high - b.low, (b.high - b.close.shift()).abs(), (b.low - b.close.shift()).abs()], axis=1).max(axis=1)
            cols[f.name] = tr.ewm(alpha=1 / n, adjust=False).mean()
        else:
            cols[f.name] = REF_FN[f.fn](cols[f.source], n, b)
    out = pd.DataFrame({"ts": b.ts, "entry": _eval(spec.entry, cols, p).fillna(False).astype(bool),
                        "exit": _eval(spec.exit, cols, p).fillna(False).astype(bool)})
    # declared convention shared with the code generator: no decision before the warm-up history exists
    # (2 + 12 x window for recursive indicators, 1 x window otherwise, plus the deepest lag used)
    lag = max([LAG_CALLS[k] for k in LAG_CALLS if f"{k}(" in spec.entry + spec.exit] or [0])
    need = 2 + sum((int(p[f.n]) if isinstance(f.n, str) else int(f.n)) * (12 if f.fn in ("rsi", "ema", "atr") else 1)
                   for f in spec.features) + lag
    out.loc[out.index < need - 1, ["entry", "exit"]] = False
    return out


def adjusted_bars(ds, symbol: str, interval: str) -> pd.DataFrame:
    """Bars back-adjusted for every split / bonus in the dataset (prices / ratio and volume x ratio before the ex-date).
    The backtester adjusts point-in-time (only actions already effective); for rules that compare price-derived
    quantities with each other or use scale-free indicators (RSI, ROC), a later split rescales the whole past uniformly,
    so the decisions are identical. A rule comparing a raw price with a constant is flagged by scale_free()."""
    b = ds.bars(symbol, interval).sort_values("ts").reset_index(drop=True).copy()
    acts = [a for a in (ds.corporate_actions() if hasattr(ds, "corporate_actions") else [])
            if a.symbol == symbol and a.kind in ("split", "bonus") and a.ratio and a.ratio != 1]
    for a in acts:
        before = b.ts.dt.date < a.ex_date
        for c in ("open", "high", "low", "close"):
            b.loc[before, c] = b.loc[before, c] / a.ratio
        b.loc[before, "volume"] = b.loc[before, "volume"] * a.ratio
    return b


def scale_free(spec: StrategySpec) -> bool:
    """True unless a price-level quantity (price field or sma/ema/highest/lowest/atr/stdev) is compared with a constant."""
    level = {"open", "high", "low", "close"} | {f.name for f in spec.features if f.fn in ("sma", "ema", "highest", "lowest", "atr", "stdev")}
    for expr in (spec.entry, spec.exit):
        for node in ast.walk(ast.parse(expr, mode="eval")):
            if isinstance(node, ast.Compare):
                sides = [node.left, *node.comparators]
                names = {n.id for side in sides for n in ast.walk(side) if isinstance(n, ast.Name)}
                consts = any(isinstance(side, ast.Constant) for side in sides)
                if consts and names & level:
                    return False
    return True


def reference_trades(sig: pd.DataFrame) -> list[tuple[pd.Timestamp, pd.Timestamp | None]]:
    """(entry signal day, exit signal day or None if still open) for a flat single-position simulation; fills are the
    next session's open."""
    out, entry = [], None
    for r in sig.itertuples(index=False):
        if entry is not None:
            if r.exit:
                out.append((entry, pd.Timestamp(r.ts)))
                entry = None
        elif r.entry:
            entry = pd.Timestamp(r.ts)
    if entry is not None:
        out.append((entry, None))
    return out


def reference_entries(sig: pd.DataFrame) -> list[pd.Timestamp]:
    return [e for e, _ in reference_trades(sig)]


# ------------------------------------------------------------------ checks
# Worked by hand: the first 14 changes gain 3.34 and lose 1.40 -> averages 0.2386 / 0.1000, RS 2.386, RSI 70.47.
# Next change -0.28 -> averages (0.2386*13)/14 = 0.2216 and (0.1*13 + 0.28)/14 = 0.1129 -> RS 1.963, RSI 66.25.
HAND_RSI = {"closes": [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
                       46.00], "n": 14, "rsi_at_14": 70.47, "rsi_at_15": 66.25}


def indicator_check() -> dict:
    """Wilder's RSI on the classic worked example (StockCharts / Wilder 1978 style data): RSI(14) at bar 14 = 70.46."""
    r = ref_rsi(pd.Series(HAND_RSI["closes"]), HAND_RSI["n"])
    got14, got15 = round(float(r.iloc[14]), 2), round(float(r.iloc[15]), 2)
    from nseql import indicators as ind
    lib = [round(float(ind.rsi(np.array(HAND_RSI["closes"][:k + 1]), 14)), 2) for k in (14, 15)]
    ok = (abs(got14 - HAND_RSI["rsi_at_14"]) < 0.06 and abs(got15 - HAND_RSI["rsi_at_15"]) < 0.06
          and abs(lib[0] - got14) < 0.01 and abs(lib[1] - got15) < 0.01)
    return {"check": "Wilder RSI hand example (reference and library)", "ok": ok, "reference": [got14, got15], "library": lib,
            "expected": [HAND_RSI["rsi_at_14"], HAND_RSI["rsi_at_15"]]}


def perturbation_check(spec: StrategySpec, bars: pd.DataFrame, cut_frac: float = 0.6, seed: int = 7) -> dict:
    b = bars.sort_values("ts").reset_index(drop=True)
    k = int(len(b) * cut_frac)
    t = b.ts.iloc[k - 1]
    rng = np.random.default_rng(seed)
    pert = b.copy()
    f = 1 + rng.normal(0, 0.05, len(b) - k)
    for c in ("open", "high", "low", "close"):
        pert.loc[k:, c] = pert.loc[k:, c].to_numpy() * f
    a, z = reference_signals(spec, b), reference_signals(spec, pert)
    same = bool((a[a.ts <= t][["entry", "exit"]].to_numpy() == z[z.ts <= t][["entry", "exit"]].to_numpy()).all())
    return {"check": "future-data perturbation", "ok": same, "cut": str(t)}


def parity_check(spec: StrategySpec, data_dir: Path, dataset_id: str, symbols: list[str], start: str, end: str, params: dict | None = None,
                 out_dir: Path | None = None, implementation: StrategySpec | None = None) -> dict:
    """Run the generated code in the sandbox on a few symbols with slots that cannot bind, and compare its entries with
    the reference reading of the rules."""
    from nseql.contracts.spec import Sizing
    from nseql.data.store import Dataset
    from nseql.research import validation as V
    from nseql.strategies.codegen import class_name, generate_source
    s = spec.model_copy(update={"sizing": Sizing(max_positions=max(len(symbols), 1), invest=0.5),
                                "stop_loss_pct": None, "take_profit_pct": None, "max_hold": None})
    impl = (implementation or spec).model_copy(update={"sizing": s.sizing, "stop_loss_pct": None, "take_profit_pct": None, "max_hold": None,
                                                      "id": s.id})
    src = generate_source(impl)                  # `implementation` exists only to prove the check catches wrong code
    ds = Dataset(Path(data_dir) / dataset_id)
    ev = V.Evaluator(Path(data_dir), "gen_" + s.id, source=src, base={"dataset": dataset_id, "symbols": symbols, "interval": s.interval},
                     out_dir=out_dir)
    r = ev.run(params=params or {}, start=start, end=end)
    if not r.get("ok"):
        return {"check": "entry/exit parity", "ok": False, "error": r.get("error")}
    got: dict[str, list] = {}
    for t in r["trades"]:
        got.setdefault(t["symbol"], []).append(pd.Timestamp(t["entry_ts"]).normalize())
    problems, compared, causal, still_open = [], 0, True, 0
    for sym in symbols:
        bars = adjusted_bars(ds, sym, s.interval)
        bars = bars[(bars.ts >= pd.Timestamp(start)) & (bars.ts <= pd.Timestamp(end) + pd.Timedelta(days=1))]
        sig = reference_signals(s, bars, params)
        days = list(sig.ts.dt.normalize())
        # the fill is the NEXT session after the signal bar; the backtest reports CLOSED round trips only, so a reference
        # trade still open at the end (or whose exit fill falls after the last bar) is reported, not compared
        nxt = lambda x: (days[days.index(x.normalize()) + 1] if days.index(x.normalize()) + 1 < len(days) else None)
        trades = reference_trades(sig)
        ref = [e for e, x in trades if x is not None and nxt(x) is not None and nxt(e) is not None]
        still_open += sum(1 for e, x in trades if x is None or nxt(x) is None)
        ref_fill = [nxt(e) for e in ref]
        g = sorted(got.get(sym, []))
        compared += len(ref_fill)
        causal &= all(x > y for x, y in zip(g, [x.normalize() for x in ref]))
        if g != sorted(ref_fill):
            missing = sorted(set(ref_fill) - set(g))[:3]
            extra = sorted(set(g) - set(ref_fill))[:3]
            problems.append(f"{sym}: {len(g)} sandbox entries vs {len(ref_fill)} reference (missing {missing}, extra {extra})")
    if not scale_free(spec):
        problems.append("rule compares a raw price level with a constant: reference adjustment would differ from the "
                        "backtester's point-in-time adjustment; not verifiable with this reference")
    return {"check": "entry/exit parity", "ok": not problems and compared > 0, "entries_compared": compared,
            "open_at_end_not_compared": still_open,
            "causal": causal, "problems": problems or (["no reference entries to compare"] if compared == 0 else [])}


MIN_PARITY_ENTRIES = 10


def verify(spec: StrategySpec, data_dir: Path, dataset_id: str, symbols: list[str], start: str, end: str, out_dir: Path | None = None,
           pool: list[str] | None = None) -> dict:
    """`pool`: more symbols to widen the parity run when the rule trades too rarely on `symbols` to judge it."""
    from nseql.data.store import Dataset
    ds = Dataset(Path(data_dir) / dataset_id)
    par, used = None, list(symbols)
    for k in (len(symbols), 12, 30, 50):          # 50 = the most positions a spec may hold (slots must never bind)
        used = pool[:max(k, len(symbols))] if pool else symbols
        par = parity_check(spec, data_dir, dataset_id, used, start, end, out_dir=out_dir)
        if not par["ok"] or par.get("entries_compared", 0) >= MIN_PARITY_ENTRIES or not pool or len(used) >= len(pool):
            break
    if par["ok"] and par.get("entries_compared", 0) < MIN_PARITY_ENTRIES:
        par = {**par, "ok": False, "inconclusive": True,
               "problems": [f"only {par.get('entries_compared', 0)} entries to compare on {len(used)} symbols (needs {MIN_PARITY_ENTRIES})"]}
    par["symbols"] = len(used)
    checks = [indicator_check(), perturbation_check(spec, ds.bars(symbols[0], spec.interval)), par]
    return {"spec": spec.id, "ok": all(c["ok"] for c in checks), "checks": checks,
            "note": "passes only if the sandboxed code trades exactly what an independent reading of the rules says"}
