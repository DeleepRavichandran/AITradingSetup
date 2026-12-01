"""Reconcile a session's stored 1-minute candles against a reference daily candle, and record every disagreement.

Nothing is corrected: the stored candles stay exactly as received; a disagreement becomes a row in `discrepancies`
with both values and the source. The reference is labelled `independent` only when it comes from a different provider
(e.g. an operator-supplied exchange bhavcopy). Angel One's own daily candle is the SAME provider through a different
endpoint: useful (it would have disagreed with the 30 Nov closing candles) but not independent confirmation.
"""
from __future__ import annotations

PRICE_TOL = 0.002          # 0.2%: tick rounding and the closing auction differ slightly between endpoints
VOLUME_TOL = 0.05          # 5%: missing minutes make the 1-minute sum a little lower than the day's volume


def day_from_minutes(store, day: str) -> dict[str, dict]:
    """Open/high/low/close/volume of each symbol's ACCEPTED 1-minute candles of `day` (quarantined ones excluded)."""
    rows = store.db.execute("SELECT symbol, ts, open, high, low, close, volume FROM events WHERE ts >= ? AND ts < ? ORDER BY symbol, ts",
                            (day, day + "T99")).fetchall()
    out: dict[str, dict] = {}
    for sym, ts, o, h, l, c, v in rows:
        d = out.setdefault(sym, {"open": o, "high": h, "low": l, "close": c, "volume": 0.0, "minutes": 0, "last_ts": ts})
        d["high"], d["low"], d["close"], d["last_ts"] = max(d["high"], h), min(d["low"], l), c, ts
        d["volume"] += v or 0.0
        d["minutes"] += 1
    return out


def compare(ours: dict[str, dict], reference: dict[str, dict], *, day: str, source: str, independent: bool) -> list[dict]:
    out = []
    for sym, ref in sorted(reference.items()):
        mine = ours.get(sym)
        if mine is None:
            out.append({"day": day, "symbol": sym, "field": "minutes", "ours": 0, "theirs": None, "rel_diff": None, "source": source,
                        "independent": independent, "note": "no accepted 1-minute candles for a symbol the reference has"})
            continue
        for f in ("open", "high", "low", "close", "volume"):
            a, b = mine.get(f), ref.get(f)
            if a is None or b is None or not b:
                continue
            rel = a / b - 1
            if abs(rel) > (VOLUME_TOL if f == "volume" else PRICE_TOL):
                note = (f"{mine['minutes']} of 375 minutes accepted" if f == "volume" else
                        "the last accepted minute was " + mine["last_ts"][11:16] if f == "close" else "")
                out.append({"day": day, "symbol": sym, "field": f, "ours": a, "theirs": b, "rel_diff": round(rel, 6), "source": source,
                            "independent": independent, "note": note})
    return out


def reconcile_day(store, day: str, reference: dict[str, dict], *, source: str, independent: bool) -> dict:
    found = compare(day_from_minutes(store, day), reference, day=day, source=source, independent=independent)
    store.add_discrepancies(found)
    syms = {r["symbol"] for r in found}
    return {"day": day, "source": source, "independent": independent, "symbols_checked": len(reference),
            "symbols_with_discrepancies": len(syms), "discrepancies": len(found)}


def angel_daily_reference(api, tokens: list[dict], day: str) -> tuple[dict[str, dict], list[str]]:
    """Angel One's daily candle for each symbol (same provider, different endpoint). Failures are listed, never filled in."""
    from datetime import datetime
    ref, failed = {}, []
    d0 = datetime.fromisoformat(day + "T09:15")
    d1 = datetime.fromisoformat(day + "T15:30")
    for t in tokens:
        try:
            df = api.candles(t["token"], "1d", d0, d1)
        except Exception as e:  # noqa: BLE001 - reported per symbol
            failed.append(f"{t['symbol']}: {type(e).__name__}")
            continue
        df = df[df["ts"].dt.strftime("%Y-%m-%d") == day] if len(df) else df
        if len(df):
            r = df.iloc[-1]
            ref[t["symbol"]] = {"open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close),
                                "volume": float(r.volume)}
        else:
            failed.append(f"{t['symbol']}: no daily candle")
    return ref, failed
