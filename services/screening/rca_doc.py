"""Root-cause analysis DOCUMENTS (daily and weekly). Not to be confused with rca.py, the per-trade cause labeller.

Root-cause analysis documents (operator request 2026-11-30: "always prepare RCA document").

Every finished daily review writes RCA.md next to its review.json, and regenerates the RCA of its trading week
(experiments/daily_review/_weekly/<ISO year>-W<week>.md). Built only from the stored review: no number is
estimated, a missing review is shown as missing, and one day is one sample (lessons are hypotheses to test, never
rule changes).
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

INR = lambda x: "—" if x is None else (f"−₹{abs(x):,.0f}" if x < 0 else f"₹{x:,.0f}")
PCT = lambda x: "—" if x is None else f"{x:+.2%}"


def _counts(rev: dict) -> dict:
    """Trades / won / net / charges for one review. Older reviews have no trade report: fall back to the loss study,
    which is reconciled against the ledger (charges are then not recorded separately)."""
    tr = rev.get("trade_report") or {}
    if tr:
        return {"trades": tr.get("round_trips", 0) or 0, "won": tr.get("won", 0) or 0, "net": tr.get("net_inr"),
                "charges": tr.get("charges_inr"), "gross": tr.get("gross_inr"), "source": "trade report"}
    ls = rev.get("loss_study") or {}
    rec = ls.get("reconciliation") or {}
    n = rec.get("ledger_round_trips", ls.get("trades")) or 0
    wr = ls.get("win_rate")
    return {"trades": n, "won": round(n * wr) if wr is not None else None,
            "net": rec.get("ledger_net_inr", ls.get("net_inr")), "charges": None, "gross": None,
            "source": "loss study (ledger-reconciled; this review predates the trade report)"} if ls else \
           {"trades": None, "won": None, "net": None, "charges": None, "gross": None, "source": "not recorded"}


def daily(rev: dict) -> str:
    tr = rev.get("trade_report") or {}
    trades = tr.get("trades") or []
    L = [f"# RCA: {rev.get('day')} ({rev.get('account')})", "",
         f"_Generated {rev.get('generated_at', '')} from the evening review; paper trading only, real orders off._", ""]
    # 1. summary
    L += ["## 1. Result", ""]
    if tr:
        L += [f"- **{tr.get('round_trips', 0)} trades: {tr.get('won', 0)} won, {tr.get('lost', 0)} lost**",
              f"- Net **{INR(tr.get('net_inr'))}** after {INR(tr.get('charges_inr'))} charges ({INR(tr.get('gross_inr'))} before charges)"]
        g, c = tr.get("gross_inr"), tr.get("charges_inr") or 0
        if g is not None and tr.get("net_inr") is not None and tr["net_inr"] < 0:
            L.append("- Main driver: " + ("**charges** (trading was roughly flat before costs)" if g >= -0.5 * c
                                         else "**the trades themselves** (they lost before charges)"))
    else:
        c = _counts(rev)
        L.append(f"- {c['trades']} trades, {c['won'] if c['won'] is not None else '—'} won; net **{INR(c['net'])}** "
                 f"(source: {c['source']}; charges not recorded separately)")
    L.append("")
    # 2. trades
    if trades:
        L += ["## 2. What happened", "", "| Bought | Sold | Stock | Strategy | Held | Net | Outcome | Why |", "|---|---|---|---|---|---|---|---|"]
        for t in trades:
            L.append(f"| {t.get('bought', '')} | {t.get('sold', '')} | {t.get('symbol', '')} | {t.get('strategy', '')} | "
                     f"{t.get('held_min', '')} min | {INR(t.get('net_inr'))} | {t.get('outcome', '')} | {t.get('why', '')} |")
        L.append("")
    # 3. root causes
    L += ["## 3. Root causes (patterns in the losing trades)", ""]
    nt = tr.get("next_time") if isinstance(tr.get("next_time"), list) else []
    if nt:
        for p in nt:
            L.append(f"- **{p.get('meaning')}** {p.get('trades')} trade(s), {INR(-abs(p.get('lost_inr') or 0))}.")
    else:
        L.append("- No recurring pattern stood out in the losing trades.")
    ls = rev.get("loss_study") or {}
    found = [f"{f['label']}: {b['bucket']}" for f in ls.get("factors", []) for b in f.get("buckets", []) if b.get("finding")]
    L += ["- Statistically separated losers from winners: " + ("; ".join(found) if found else
          "no single factor did on this day (one day is a small sample)"), ""]
    # 4. what protected the account
    gates = (rev.get("opportunities") or {}).get("gate_review") or []
    if gates:
        L += ["## 4. What the safety layers did", ""]
        for g in gates:
            if g.get("decision") == "accepted":
                continue
            v = g.get("avg_30min_net")
            verdict = "it **protected** the account" if v is not None and v < 0 else "it may have **cost** opportunities (hindsight)"
            L.append(f"- '{g['reason']}' refused {g['setups']:,} setups; 30 minutes later they averaged {PCT(v)} after costs: {verdict}.")
        L.append("")
    # 5. strategy quality
    db = rev.get("day_backtest") or {}
    if db:
        fam = sorted([x for x in (db.get("by_family") or []) if isinstance(x, dict) and x.get("net_per_trade") is not None],
                     key=lambda x: x["net_per_trade"])
        sp = db.get("share_positive")
        L += ["## 5. Strategy quality (each strategy run on its own; not account trades)", "",
              f"- {db.get('traded', '—')} of {db.get('strategies', '—')} strategies traded; "
              + (f"{sp:.0%} of them made money (about half would by luck alone)." if isinstance(sp, (int, float)) else "share positive not recorded.")]
        if fam:
            L.append(f"- Weakest type: {fam[0]['group']} ({INR(fam[0]['net_per_trade'])} per trade); "
                     f"strongest: {fam[-1]['group']} ({INR(fam[-1]['net_per_trade'])} per trade).")
        L.append("")
    # 6. context
    L += ["## 6. Context", ""]
    if (rev.get("benchmarks") or {}).get("plain"):
        L.append(f"- Benchmarks: {rev['benchmarks']['plain']}")
    fa = rev.get("fundamental_agent") or {}
    if (fa.get("market") or {}).get("plain"):
        L.append(f"- Market (observation only): {fa['market']['plain']}")
    mc = (rev.get("monte_carlo") or {}).get("plain")
    if mc:
        L.append(f"- Trade-order luck: {mc}")
    L.append("")
    # 7. operations
    steps = rev.get("steps") or {}
    bad = {k: v for k, v in steps.items() if v.get("state") != "done"}
    L += ["## 7. Operations", ""]
    L += [f"- Review step **{k}** {v.get('state')}: {str(v.get('error', ''))[:200]}" for k, v in bad.items()] or ["- Every review step completed."]
    L.append("")
    # 8. evidence
    ig = rev.get("integrity") or {}
    L += ["## 8. Evidence verdict", "", f"- {ig.get('verdict_plain') or 'not available'}"]
    for w in (ig.get("weaknesses") or [])[:4]:
        L.append(f"- Known weakness: {w}")
    L.append("")
    # 9. actions
    L += ["## 9. Actions", ""]
    if nt:
        for p in nt:
            L.append(f"- Hypothesis to test: *{p.get('next_time')}* (decided by: {p.get('decided_by', 'an experiment on unseen days')})")
    L += [f"- {tr.get('rule') or 'A next-time change goes live only after it beats the current rules on days it was not designed on.'}",
          "- No rule was changed by this review.", ""]
    return "\n".join(L)


def week_of(day: str) -> tuple[date, date, str]:
    d = date.fromisoformat(day)
    mon = d - timedelta(days=d.weekday())
    y, w, _ = d.isocalendar()
    return mon, mon + timedelta(days=4), f"{y}-W{w:02d}"


def weekly(exp_dir: Path, day: str) -> tuple[str, str]:
    """(markdown, week label) for the Monday..Friday week containing `day`, from every account's stored reviews."""
    mon, fri, label = week_of(day)
    base = Path(exp_dir) / "daily_review"
    revs = {}
    for f in sorted(base.glob("*/*/review.json")) if base.exists() else []:
        d = f.parent.name
        if mon.isoformat() <= d <= fri.isoformat():
            try:
                revs[(d, f.parent.parent.name)] = json.loads(f.read_text())
            except ValueError:
                pass
    L = [f"# Weekly RCA: {label} ({mon} to {fri})", "", "_From the stored evening reviews; paper trading only, real orders off._", "",
         "## 1. Day by day", "", "| Day | Account | Trades | Won / lost | Net | Charges | Before charges |", "|---|---|---|---|---|---|---|"]
    tot = {"trades": 0, "won": 0, "net": 0.0, "charges": 0.0, "gross": 0.0}
    partial = False
    seen_days = {d for d, _ in revs}
    missing = [(mon + timedelta(days=i)).isoformat() for i in range(5) if (mon + timedelta(days=i)).isoformat() not in seen_days
               and (mon + timedelta(days=i)) <= date.fromisoformat(day)]
    rows = [(d, acc, r) for (d, acc), r in revs.items()] + [(d, None, None) for d in missing]
    for d, acc, r in sorted(rows, key=lambda x: (x[0], x[1] or "")):
        if r is None:
            L.append(f"| {d} | — | no review recorded | | | | |")
            continue
        c = _counts(r)
        mark = "" if c["source"] == "trade report" else " ¹"
        partial |= bool(mark)
        lost = (c["trades"] - c["won"]) if c["won"] is not None and c["trades"] is not None else None
        L.append(f"| {d} | {acc} | {c['trades'] if c['trades'] is not None else '—'}{mark} | "
                 f"{c['won'] if c['won'] is not None else '—'} / {lost if lost is not None else '—'} | {INR(c['net'])}{mark} | "
                 f"{INR(c['charges'])} | {INR(c['gross'])} |")
        tot["trades"] += c["trades"] or 0
        tot["won"] += c["won"] or 0
        tot["net"] += c["net"] or 0.0
        tot["charges"] += c["charges"] or 0.0
        tot["gross"] += c["gross"] or 0.0
    L += [f"| **Week** | | **{tot['trades']}** | **{tot['won']} / {tot['trades'] - tot['won']}** | **{INR(tot['net'])}** | "
          f"**{INR(tot['charges'])}{' ²' if partial else ''}** | **{INR(tot['gross'])}{' ²' if partial else ''}** |", ""]
    if partial:
        L += ["¹ This review predates the trade report: counts and net come from the loss study, reconciled against the trade ledger.",
              "² Charges and before-charges totals cover only the days with a trade report.", ""]
    # recurring causes
    pats: dict[str, dict] = {}
    for (d, _), r in revs.items():
        for p in ((r.get("trade_report") or {}).get("next_time") or []):
            if not isinstance(p, dict):
                continue
            a = pats.setdefault(p.get("meaning", "?"), {"days": set(), "trades": 0, "lost": 0.0, "next": p.get("next_time")})
            a["days"].add(d); a["trades"] += p.get("trades", 0) or 0; a["lost"] += abs(p.get("lost_inr") or 0)
    L += ["## 2. Recurring root causes", ""]
    if pats:
        for m, a in sorted(pats.items(), key=lambda kv: -kv[1]["lost"]):
            L.append(f"- **{m}** on {len(a['days'])} day(s), {a['trades']} trade(s), {INR(-a['lost'])}. To test: *{a['next']}*")
    else:
        L.append("- None recorded.")
    # gates
    g: dict[str, dict] = {}
    for (_, _), r in revs.items():
        for x in ((r.get("opportunities") or {}).get("gate_review") or []):
            if x.get("decision") == "accepted" or x.get("avg_30min_net") is None:
                continue
            a = g.setdefault(x["reason"], {"setups": 0, "w": 0.0})
            a["setups"] += x["setups"]; a["w"] += x["setups"] * x["avg_30min_net"]
    L += ["", "## 3. Safety layers over the week", ""]
    L += [f"- '{k}' refused {a['setups']:,} setups averaging {PCT(a['w'] / a['setups'])} 30 minutes later"
          + (" (protected the account)" if a["w"] < 0 else " (may have cost opportunities; hindsight)") for k, a in g.items()] or ["- No refusals recorded."]
    # ops
    ops = [f"- {d} {acc}: review step **{k}** {v.get('state')}: {str(v.get('error', ''))[:160]}"
           for (d, acc), r in sorted(revs.items()) for k, v in (r.get("steps") or {}).items() if v.get("state") != "done"]
    L += ["", "## 4. Operations", ""] + (ops or ["- Every recorded review completed."])
    if missing:
        L.append(f"- Sessions with no review recorded: {', '.join(missing)} (run `daily-review` for them to complete this RCA).")
    latest = [r.get("integrity") or {} for (_, _), r in sorted(revs.items()) if (r.get("integrity") or {}).get("verdict_plain")]
    L += ["", "## 5. Evidence verdict (latest)", "", f"- {latest[-1]['verdict_plain'] if latest else 'not available'}"]
    L += [f"- Known weakness: {w}" for w in ((latest[-1].get("weaknesses") or []) if latest else [])]
    L += ["",
          "## 6. What this week does and does not show", "",
          "- A few sessions are a small sample: patterns are hypotheses for the backtest and forward shadow portfolios, not rule changes.",
          "- Safety layers limit damage; they do not create an edge. Whether a filter creates one is decided on unseen data.", ""]
    return "\n".join(L), label


def data_quality(account: Path, day: str, *, screening_only: bool = False) -> dict | None:
    """What the feed delivered and how late the decisions were, from the account's own store (2026-11-27: 354 late
    candles and 163 catch-up minutes made Friday a data day as much as a trading day, and the RCA did not say so)."""
    import sqlite3
    db = Path(account) / "screening.sqlite"
    if not db.exists():
        return None
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        query = "SELECT mode, lag_s, minute FROM cycles WHERE status='processed' AND minute >= ? AND minute < ?"
        if screening_only:
            query += " AND mode != 'warmup'"
        records = con.execute(query, (day, nxt)).fetchall()
        cyc = [(mode, lag) for mode, lag, _ in records]
        try:                                   # catch-up minutes decided together in a burst (> 5 at once) = an outage backlog
            burst = con.execute("SELECT COALESCE(SUM(n),0) FROM (SELECT COUNT(*) n FROM cycles WHERE status='processed' AND mode='catch-up' "
                                "AND minute >= ? AND minute < ? AND decided_at IS NOT NULL GROUP BY substr(decided_at,1,19) HAVING n > 5)",
                                (day, nxt)).fetchone()[0]
        except sqlite3.OperationalError:
            burst = 0
        ev = con.execute("SELECT COUNT(*), SUM(late), COUNT(DISTINCT symbol) FROM events WHERE ts >= ? AND ts < ?", (day, nxt)).fetchone()
        try:
            q = con.execute("SELECT COUNT(*), SUM(reason LIKE 'suspect%'), MIN(ts), MAX(ts) FROM event_quarantine WHERE ts >= ? AND ts < ?",
                            (day, nxt)).fetchone()
        except sqlite3.OperationalError:            # an account created before quarantine existed
            q = (0, 0, None, None)
    finally:
        con.close()
    if not cyc and not ev[0]:
        return None
    lags = sorted(l for _, l in cyc if l is not None)
    syms = ev[2] or 0
    cu = sum(1 for m, _ in cyc if m == "catch-up")
    return {"last_processed": max((row[2] for row in records), default=None), "minutes": len(cyc), "catch_up": cu, "outage_backlog": int(burst), "late_data": cu - int(burst),
            "lag_p50_s": lags[len(lags) // 2] if lags else None, "lag_max_s": lags[-1] if lags else None,
            "bars": ev[0], "late_bars": int(ev[1] or 0), "symbols": syms, "missing_bars": max(0, syms * 375 - (ev[0] or 0)),
            "quarantined": int(q[0] or 0), "suspect": int(q[1] or 0), "quarantine_from": (q[2] or "")[11:16], "quarantine_to": (q[3] or "")[11:16]}


def data_section(dq: dict | None) -> str:
    if not dq:
        return ""
    bad = dq["catch_up"] > 10 or dq["late_bars"] > 50 or dq.get("quarantined", 0) > 0
    L = ["", "## 11. Data quality (what the feed delivered)", "",
         f"- {dq['minutes']} minutes processed; **{dq['catch_up']} catch-up** (decided too late to trade new buys"
         + (f": {dq.get('outage_backlog', 0)} recovered in bursts after an outage, {dq.get('late_data', dq['catch_up'])} late data)" if "outage_backlog" in dq else ")")
         + (f", {dq['catch_up'] / max(dq['minutes'], 1):.0%} of the session" if dq["minutes"] else ""),
         f"- Candles: {dq['bars']:,} from {dq['symbols']} stocks; **{dq['late_bars']} arrived late**; about {dq['missing_bars']} missing",
         f"- Decision lag: median {dq['lag_p50_s']:.0f} s, worst {dq['lag_max_s']:.0f} s" if dq["lag_p50_s"] is not None else "- Decision lag: not recorded"]
    if dq.get("quarantined"):
        L.append(f"- **{dq['quarantined']} candles refused** ({dq['suspect']} suspicious: volume and price that one minute cannot have; "
                 f"the rest impossible), between {dq['quarantine_from']} and {dq['quarantine_to']}. Nothing was filled, stopped or "
                 "valued on them; an order waiting on such a stock filled on its next good candle.")
    if bad:
        L.append("- **This was a data-quality day:** part of the result reflects the feed, not the strategy. Check the feed errors "
                 "(Angel One rate limits) before drawing conclusions about the trades.")
    return "\n".join(L) + "\n"


def write(exp_dir: Path, rev: dict, out_dir: Path) -> dict:
    """Write the daily RCA and refresh the week's RCA. Returns the paths."""
    p = Path(out_dir) / "RCA.md"
    doc = daily(rev)
    ev = Path(exp_dir) / "premarket" / f"{rev['day']}.eval.json"
    sel = Path(exp_dir) / "premarket" / f"{rev['day']}.json"
    if ev.exists() and sel.exists():
        e, s = json.loads(ev.read_text()), json.loads(sel.read_text())
        doc += "\n".join(["", "## 10. Pre-market shadow selection (not traded)", "",
                          f"- Chosen at {s['decided_at']}" + (" (AFTER the open: not evidence)" if s.get("late") else " (before the open)")
                          + f": {', '.join(s['selected'])}",
                          f"- Open-to-close: selected {PCT(e.get('selected_move'))}, the rest {PCT(e.get('others_move'))}, "
                          f"random pick {PCT(e.get('placebo_move'))}",
                          f"- Bot trades: {e['bot_trades_selected']} in selected stocks ({INR(e['bot_net_selected'])}), "
                          f"{e['bot_trades_others']} in the rest ({INR(e['bot_net_others'])})",
                          "- One day decides nothing: a reading needs 20 on-time sessions.", ""])
    doc += data_section(data_quality(Path(exp_dir) / "screening" / rev["account"], rev["day"]))
    p.write_text(doc, encoding="utf-8")
    md, label = weekly(exp_dir, rev["day"])
    w = Path(exp_dir) / "daily_review" / "_weekly" / f"{label}.md"
    w.parent.mkdir(parents=True, exist_ok=True)
    w.write_text(md, encoding="utf-8")
    return {"daily": str(p), "weekly": str(w)}
