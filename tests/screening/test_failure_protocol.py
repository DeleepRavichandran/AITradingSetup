"""Failure intelligence protocol: frozen conditions that can only get stricter, prospective evaluation, three halt levels with
exits always available, a recovery protocol that needs evidence and an operator, and dossier statistics computed only from
the recorded trades given to them (constructed test data here; the dashboard fixture is from the real live account)."""
import copy

import numpy as np
import pandas as pd
import pytest

from nseql.screening import failure as F
from nseql.screening.evidence_guard import GuardedLedger
from nseql.screening.integrity import Ledger
from tests.screening.test_core_defects import T, fills, flat, rules, run, sched


def rts(nets, start="2026-12-02", per_day=4):
    rows = []
    for k, n in enumerate(nets):
        d = (pd.Timestamp(start) + pd.Timedelta(days=k // per_day)).strftime("%Y-%m-%d")
        rows.append({"config_id": f"c{k % 3}", "symbol": ["AAA", "BBB", "CCC"][k % 3], "entry_ts": f"{d}T{10 + k % per_day:02d}:00:00",
                     "exit_ts": f"{d}T{10 + k % per_day:02d}:30:00", "decided_at": f"{d}T09:59:00", "qty": 10.0, "entry": 100.0, "exit": 100.0,
                     "charges": 8.0, "net": float(n), "ret": float(n) / 1000, "score": None, "regime": None})
    return pd.DataFrame(rows)


def test_criteria_are_frozen_in_the_ledger_and_can_only_get_stricter(tmp_path):
    led = GuardedLedger(Ledger(tmp_path), "evaluation")
    first = F.freeze(led, at="2026-12-01T18:00:00")
    assert first["hash"] == F.criteria_hash() and F.freeze(led)["frozen_at"] == "2026-12-01T18:00:00"     # same criteria: no new entry
    looser = copy.deepcopy(F.FAILURE_CRITERIA)
    looser["version"] = "fi-1.1"
    looser["strategy"]["F3_drawdown"]["dd_frac"] = 0.03                     # "let it lose more" after a bad week: refused
    with pytest.raises(PermissionError, match="only get stricter"):
        F.freeze(led, looser)
    stricter = copy.deepcopy(F.FAILURE_CRITERIA)
    stricter["version"] = "fi-1.1"
    stricter["strategy"]["F3_drawdown"]["dd_frac"] = 0.01
    assert F.freeze(led, stricter)["version"] == "fi-1.1"
    with pytest.raises(PermissionError):
        GuardedLedger(Ledger(tmp_path), "research").append("failure_criteria", "x", {})                      # research cannot write criteria


def test_strategy_conditions_use_only_prospective_round_trips():
    bad = rts([-60 + (k % 7) for k in range(40)])
    pro = bad[bad["entry_ts"] >= "2099-01-01"]                                                              # frozen after all of them
    assert not any(c["breached"] for c in F.check_strategy(pro, 100_000))
    res = {c["id"]: c for c in F.check_strategy(bad, 100_000)}                                              # all prospective
    assert res["F1_losing"]["breached"] and res["F3_drawdown"]["breached"] and res["F3_drawdown"]["value"] == float(bad.net.sum())
    few = {c["id"]: c for c in F.check_strategy(rts([-60] * 10), 100_000)}
    assert not few["F1_losing"]["decided"] and not few["F1_losing"]["breached"]                             # under 30: undecided
    inv = {c["id"]: c for c in F.check_strategy(rts([-20 + (k % 5) for k in range(120)]), 100_000)}
    assert inv["X1_negative_edge"]["breached"] and inv["X1_negative_edge"]["invalidation"]


def test_dossier_statistics_come_from_the_records():
    nets = [50, -20, -30, -40, 10, -5, -6, -7, -8, 100, -1, -2]
    rt = rts(nets)
    daily = rt.assign(day=rt.exit_ts.str[:10]).groupby("day").net.sum()
    d = F.dossier("x", rt, daily, capital=100_000, frozen_at=None, context={"configs_tried": 6120, "catch_up_share": 0.44})
    q = d["q2_where_it_loses"]
    assert q["streaks"] == {"max_consecutive_losses": 4, "current_losing_streak": 2, "losing_runs": 3, "mean_losing_run": 3.0}
    assert [w["net_inr"] for w in q["worst_sessions"]] == sorted(daily.round(2).tolist())[:5]
    assert q["tails"]["worst_trade_inr"] == -40.0 and q["risk_of_ruin"]["probability"] is None              # 3 sessions: not guessed
    assert sum(c["trades"] for c in q["heatmap_weekday_hour"]["cells"]) == len(nets)
    risks = {m["risk"] for m in d["q1_misleading"]}
    assert {"small sample", "selection / multiple testing", "data quality", "no prospective test"} <= risks
    assert q["losing_periods"][0]["depth_inr"] == round(float((daily.cumsum() - daily.cumsum().cummax().clip(lower=0)).min()), 2)


def test_risk_of_ruin_is_a_reproducible_resample_of_recorded_days():
    daily = pd.Series(np.r_[[-900.0] * 6, [300.0] * 6])
    a = F.risk_of_ruin(daily, 100_000, loss_frac=0.05, horizon=30, draws=500)
    assert a == F.risk_of_ruin(daily, 100_000, loss_frac=0.05, horizon=30, draws=500) and 0 < a["probability"] < 1
    assert F.risk_of_ruin(pd.Series([10.0] * 12), 100_000)["probability"] == 0.0


def test_strategy_suspension_blocks_its_new_entries_but_never_its_exits(tmp_path):
    sch = sched(tmp_path, [("AAA", True), ("BBB", True)], {"09:20": {0: "BUY"}, "09:24": {1: "BUY"}, "09:26": {0: "EXIT"}},
                portfolio=rules(100_000, per_trade_pct=0.1))
    bars = flat(100.0, 14)
    run(sch, {k: v for k, v in bars.items() if k <= "09:22"})
    assert len(fills(sch, "BUY")) == 1
    sch.engine.x.suspended = {0: "orb: F1_losing", 1: "orb: F1_losing"}                 # both suspended after config 0 entered
    run(sch, {k: v for k, v in bars.items() if "09:23" <= k})
    buys = sch.store.db.execute("SELECT alloc_status, alloc_reason FROM signals WHERE decision='BUY' AND config_id=(SELECT id FROM configs WHERE idx=1)").fetchall()
    assert buys and buys[0][0] == "rejected" and buys[0][1].startswith("strategy suspended: orb")
    assert sch.store.db.execute("SELECT COUNT(*) FROM paper_orders WHERE side='BUY'").fetchone()[0] == 1
    assert len(fills(sch, "SELL")) == 1 and sch.engine.pos[0] == 0                       # the protective exit still happened


def test_halts_end_only_through_the_recovery_protocol(tmp_path):
    ev = GuardedLedger(Ledger(tmp_path), "evaluation")
    op = GuardedLedger(Ledger(tmp_path), "operator")
    assert F.suspend(ev, "portfolio", "account", "P2_repeated_loss_limit", "2 of 5 sessions") is not None
    assert F.suspend(ev, "portfolio", "account", "P2_repeated_loss_limit", "again") is None                     # not duplicated
    s = F.state(Ledger(tmp_path))["suspended"][0]
    bad = F.recovery_check("portfolio", "account", suspended_at=s["since"], data={"refused_suspect": 3, "catch_up_share": 0.5},
                           reconciliation={"ok": True}, revalidations=[], integrity_active=[])
    with pytest.raises(PermissionError, match="data integrity restored"):
        F.resume(op, "portfolio", "account", operator="op", reason="cooldown over", checks=bad)                 # time alone: refused
    good = F.recovery_check("portfolio", "account", suspended_at=s["since"], data={"refused_suspect": 0, "catch_up_share": 0.05},
                            reconciliation={"ok": True}, revalidations=[], integrity_active=[])
    with pytest.raises(PermissionError, match="operator"):
        F.resume(op, "portfolio", "account", operator="", reason="", checks=good)
    with pytest.raises(PermissionError):
        F.resume(GuardedLedger(Ledger(tmp_path), "evaluation"), "portfolio", "account", operator="op", reason="checks pass", checks=good)
    F.resume(op, "portfolio", "account", operator="op", reason="data restored and reconciled", checks=good)
    assert F.state(Ledger(tmp_path))["suspended"] == []
    # a strategy needs a passed re-check recorded AFTER its suspension, and an invalidated one never resumes
    F.suspend(ev, "strategy", "orb", "F1_losing", "p=0.01")
    s = F.state(Ledger(tmp_path))["suspended"][0]
    ck = F.recovery_check("strategy", "orb", suspended_at=s["since"], data={"refused_suspect": 0, "catch_up_share": 0.0},
                          reconciliation={"ok": True}, revalidations=[{"target": "orb", "at": "2000-01-01", "passed": True}], integrity_active=[])
    assert not ck[2]["passed"]
    F.invalidate(ev, "orb", "X1")
    with pytest.raises(PermissionError, match="invalidated"):
        F.resume(op, "strategy", "orb", operator="op", reason="try again", checks=[{"check": "x", "passed": True}], invalidated=True)


def test_evaluate_records_suspensions_from_prospective_evidence_only(tmp_path):
    from tests.screening.test_integrity import _account
    acc = _account(tmp_path / "exp" / "screening" / "live_f_v14", 25, {"rules_version": "1.4"})
    led = GuardedLedger(Ledger(tmp_path / "exp"), "evaluation")
    r = F.evaluate(acc, led, data_quality={"minutes": 375, "catch_up": 200, "suspect": 0, "day": "2026-11-17"})
    assert r["criteria_frozen_at"] and r["dossiers"][0]["methodology"] == "whole account"
    assert all(d["prospective_round_trips"] == 0 for d in r["dossiers"])              # everything recorded predates the freeze
    assert not any(c["breached"] for c in r["system"]) and r["new_suspensions"] == [] # 53% catch-up, but before the freeze
    assert Ledger(tmp_path / "exp").entries("failure_criteria")


def test_recovery_requires_new_processed_minutes(tmp_path):
    import sqlite3
    from nseql.screening.rca_doc import data_quality

    root = tmp_path / "paper #1"
    root.mkdir()
    db = sqlite3.connect(root / "screening.sqlite")
    db.executescript("""
        CREATE TABLE cycles(minute TEXT, mode TEXT, lag_s REAL, status TEXT);
        CREATE TABLE events(ts TEXT, late INTEGER, symbol TEXT);
        INSERT INTO cycles VALUES ('2026-12-07T09:46:00','warmup',0,'processed'),
          ('2026-12-07T09:47:00','catch-up',75,'processed'),
          ('2026-12-07T09:51:00','live',0,'no_data');
    """)
    db.close()
    dq = data_quality(root, "2026-12-07", screening_only=True)
    assert dq["minutes"] == dq["catch_up"] == 1
    halt = "2026-12-07T09:49:45"
    assert F.recovery_data(dq, halt) == {}
    assert F.recovery_data(dict(dq, minutes=0), halt) == {}
    later = dict(dq, last_processed="2026-12-07T10:10:00", minutes=20)
    assert F.recovery_data(later, halt) == {"refused_suspect": 0, "catch_up_share": 0.05}
