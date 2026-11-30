"""Phase 'brain validation': staged validation, clustered inference, holdout reuse, protected evidence, research agenda,
adaptation recommendations. Deliberate failure injection throughout."""
import hashlib
import json
import sqlite3

import numpy as np
import pytest

from nseql.screening import evidence_guard as G
from nseql.screening import integrity as I
from nseql.screening import research_agenda as RA
from nseql.screening import validation_protocol as V


# ------------------------------------------------------------------ inference
def test_correlated_observations_do_not_inflate_significance():
    rng = np.random.default_rng(1)
    naive = clus = 0
    for _ in range(300):
        x = rng.normal(0, 0.01, 30)[:, None] + rng.normal(0, 0.002, (30, 40))       # shared session moves, no signal
        naive += I.t_test(x.ravel())["p"] < 0.05
        clus += V.cluster_test(x.ravel(), np.repeat(np.arange(30), 40))["p"] < 0.05
    assert naive / 300 > 0.2 and clus / 300 <= 0.09                                  # the old way is badly inflated


def test_a_planted_session_level_signal_is_still_detected():
    rng = np.random.default_rng(2)
    found = 0
    for _ in range(50):
        x = 0.006 + rng.normal(0, 0.01, 30)[:, None] + rng.normal(0, 0.002, (30, 40))
        found += V.cluster_test(x.ravel(), np.repeat(np.arange(30), 40))["p"] < 0.05
    assert found / 50 >= 0.8          # power is kept (0.6% vs a 1% session spread over 30 sessions; 0.4% would be ~62%)


# ------------------------------------------------------------------ stages
def test_partition_is_registered_once_and_the_holdout_only_grows(tmp_path):
    L = I.Ledger(tmp_path)
    days = [f"2026-01-{d:02d}" for d in range(1, 31)]
    p = V.register_partition(L, "k", days, "fp1", "defs1")
    dev, emb, hold = V.split(days, p)
    assert dev[-1] < emb[0] < hold[0] and len(emb) == V.EMBARGO_SESSIONS
    more = days + ["2026-02-01", "2026-02-02"]
    assert V.register_partition(L, "k", more, "fp2", "defs2") == p                    # not re-split
    assert V.split(more, p)[2][-2:] == ["2026-02-01", "2026-02-02"]                 # new data joins the holdout


def test_holdout_reuse_by_modified_definitions_is_detected(tmp_path):
    L = I.Ledger(tmp_path)
    assert V.holdout_access(L, "k", "defs1", "fp")["reused"] is False
    assert V.holdout_access(L, "k", "defs1", "fp")["reused"] is False                # the same definitions again
    assert V.holdout_access(L, "k", "defs2-tuned", "fp")["reused"] is True           # tuned after looking: not independent


def test_missing_or_small_holdout_never_qualifies():
    dev = {"n": 400, "clusters": 20}
    assert V.decide(dev, True, None, False, False)[0] == "validation candidate"
    assert V.decide(dev, True, {"n": 10, "clusters": 2}, True, False)[0] == "validation candidate"
    assert V.decide(dev, True, {"n": 400, "clusters": 12}, True, True)[0] == "validation candidate"    # reused holdout
    assert V.decide(dev, True, {"n": 400, "clusters": 12}, False, False)[0] == "rejected"
    assert V.decide(dev, True, {"n": 400, "clusters": 12}, True, False)[0] == "holdout-supported finding"
    assert V.decide({"n": 10, "clusters": 3}, True, None, False, False)[0] == "insufficient evidence"
    assert "validated" not in " ".join(V.STATUSES)


# ------------------------------------------------------------------ protected evidence
def test_research_role_cannot_write_decisions_criteria_or_protocols(tmp_path):
    R = G.GuardedLedger(I.Ledger(tmp_path), "research")
    R.append("result", "X", {"status": "rejected"})
    for kind in ("decision", "criteria", "protocol", "holdout_access", "suspension", "acknowledged"):
        with pytest.raises(G.RoleError):
            R.append(kind, "X", {"decision": "approve"})
    with pytest.raises(G.RoleError):
        G.GuardedLedger(I.Ledger(tmp_path), "evaluation").append("decision", "challenger", {"decision": "approve"})


def test_a_rechained_rewrite_passes_verify_but_fails_the_anchor(tmp_path):
    L = I.Ledger(tmp_path)
    for k in range(5):
        L.append("result", f"H{k}", {"status": "falsified"})
    a = G.anchor(tmp_path, L, note="test")
    assert a["backup_ok"] and G.verify_anchors(tmp_path, L)["ok"]
    # an attacker with file access rewrites a failed result as a success and recomputes every hash
    db = sqlite3.connect(L.path)
    db.execute("DROP TRIGGER entries_no_update")
    rows = db.execute("SELECT seq, at, kind, subject, body FROM entries ORDER BY seq").fetchall()
    prev = "genesis"
    for seq, at, kind, subject, body in rows:
        if seq == 2:
            body = json.dumps({"status": "survived"}, sort_keys=True)
        d = I._digest(prev, at, kind, subject, body)
        db.execute("UPDATE entries SET body=?, prev=?, digest=? WHERE seq=?", (body, prev, d, seq))
        prev = d
    db.commit()
    db.close()
    assert L.verify()["ok"]                                                           # the chain alone is fooled
    v = G.verify_anchors(tmp_path, L)
    assert not v["ok"] and "history rewritten" in v["problems"][0]["problem"]          # the anchor is not
    assert "same-user" in v["residual_risk"]


def test_a_tampered_anchor_log_is_detected(tmp_path):
    L = I.Ledger(tmp_path)
    L.append("result", "H", {"status": "falsified"})
    G.anchor(tmp_path, L)
    G.anchor(tmp_path, L)
    f = G.anchor_dir(tmp_path) / "anchors.jsonl"
    lines = f.read_text().splitlines()
    first = json.loads(lines[0])
    first["entries"] = 99
    f.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
    assert any(p["problem"] == "anchor log altered" for p in G.verify_anchors(tmp_path, L)["problems"])


# ------------------------------------------------------------------ research agenda and adaptation
def test_rejected_questions_are_not_reopened_without_new_evidence():
    k = {"K-PATTERN-opening": {"id": "K-PATTERN-opening", "status": "unverified hypothesis", "statement": "Bought early. Proposed test: No entries before 09:46.",
                               "evidence": {"trades": 20, "days": 3, "lost_inr": -400}}}
    qs = RA.questions({}, knowledge=k)
    assert qs and qs[0]["falsification"] and qs[0]["experiment"] and qs[0]["alternatives"]
    qid = qs[0]["id"]
    k[qid] = {"id": qid, "status": "contradicted finding", "evidence": {"evidence_size": 20}}
    assert not any(q["id"] == qid for q in RA.questions({}, knowledge=k))           # rejected, nothing new: not reopened
    k["K-PATTERN-opening"]["evidence"]["trades"] = 40
    assert any(q["id"] == qid and q.get("reopened") for q in RA.questions({}, knowledge=k))


def test_recommendations_never_switch_on_recent_profit_alone():
    rep = {"hypotheses": [{"id": "H-EDGE", "status": "abstain"}], "validation": {"drift": {"alarm": False}}, "suspension": {"triggered": []}}
    hist = {"report": {"segments": {"holdout": {"vs": {"incumbent": {"cash": {"reading": "indistinguishable"}}},
                                                "challenger_vs_incumbent": {"reading": "ahead (interval above zero)"}}}}}
    recs = {r["methodology"]: r for r in RA.recommendations(rep, {}, hist)}
    assert recs["incumbent"]["action"] == "observe" and recs["challenger"]["action"] == "investigate"
    assert all(r["action"] in RA.ACTIONS for r in recs.values()) and "switch" not in json.dumps(recs).lower()
    rep["suspension"]["triggered"] = [{"rule": "S3", "detail": "-7%"}]
    assert {r["methodology"]: r for r in RA.recommendations(rep)}["incumbent"]["action"] == "suspend"


def test_a_deliberately_overfit_selection_fails_the_sealed_holdout():
    """Try 40 noise 'strategies' on development, keep the best (classic overfitting), then open the holdout once."""
    rng = np.random.default_rng(11)
    sess = np.repeat(np.arange(30), 20)
    passes = 0
    for trial in range(20):
        dev = [rng.normal(0, 0.01, 30 * 20) for _ in range(40)]
        best = int(np.argmin([V.cluster_test(x, sess)["p"] for x in dev]))
        assert V.cluster_test(dev[best], sess)["p"] < 0.2                            # it looked good where it was chosen
        hold = rng.normal(0, 0.01, 30 * 20)                                         # no edge exists, so the holdout is noise
        passes += V.cluster_test(hold, sess)["p"] < V.ALPHA
    assert passes <= 3                                                              # ~5% by chance, not the selection's promise


def test_shadow_b_is_compared_forward_and_never_counted_as_an_account(tmp_path):
    """Prospective shadow portfolio B: compared with the incumbent on the same sessions since B started, reported as
    hypothetical, never listed among the live accounts, and never 'ahead' on a handful of sessions."""
    from nseql.screening import brain as B, integrity as I
    from tests.screening.test_integrity import _account
    exp = tmp_path / "exp"
    inc = _account(exp / "screening" / "live_s_v14", 21, {"rules_version": "1.4"})
    _account(exp / "screening" / "live_s_v14_shadow_B_bc-1_1_x21", 23, {"shadow": "B"})
    acc = I.accounts(exp)
    assert [p.name for p in acc["incumbent"]] == ["live_s_v14"]                      # the shadow is not an account
    sb = B.shadow_forward(exp, inc)
    assert sb["account"].endswith("_shadow_B_bc-1_1_x21") and sb["sessions"] == 3
    assert sb["reading"] == "too few sessions" and "hypothetical" in sb["note"]
    assert set(sb["quality_B"]) == set(sb["quality_A"])


def test_few_sessions_never_read_as_ahead():
    """Found in the screenshot review: with sessions <= the bootstrap block length (5) every resample is the whole series, so
    the 'interval' is a point and one good day read as 'ahead (interval above zero)'. Below 20 sessions there is no reading,
    in the history ablation and in the promotion gate alike."""
    import numpy as np
    from nseql.screening import history_validation as H
    from nseql.screening.contest import block_bootstrap
    d = [0.004, 0.003]
    assert block_bootstrap(np.array(d))["low"] == block_bootstrap(np.array(d))["high"]          # the degenerate interval
    r = H._excess(d, [0.0, 0.0])
    assert r["reading"].startswith("too few sessions") and r["mean_daily_excess"] > 0
    rng = np.random.default_rng(1)
    a = list(0.003 + rng.normal(0, 0.002, 40))
    assert H._excess(a, [0.0] * 40)["reading"] == "ahead (interval above zero)"               # a real effect is still read


def test_a_blocked_self_update_is_shown_never_silent(tmp_path):
    """2026-11-26: the laptop's updater refused for two days ('NOT updated: local changes in tracked files') and the lab
    traded on rules two versions old without any warning. The refusal now appears as a blocked module with the fix."""
    from nseql.screening.data_audit import update_status
    assert update_status(tmp_path)["status"] == "not configured"
    log = tmp_path / "logs" / "update.log"
    log.parent.mkdir()
    log.write_text("﻿2026-11-25 16:10:04 updated and healthy at 52b18df\n git : From https://github.com/x/y\n"
                   "2026-11-26 16:10:06 NOT updated: local changes in tracked files (left untouched)\n", encoding="utf-8")
    u = update_status(tmp_path)
    assert u["status"] == "blocked" and "local changes" in u["detail"] and "git stash" in u["detail"] and u["at"] == "2026-11-26 16:10:06"
    with log.open("a", encoding="utf-8") as f:
        f.write("2026-11-26 19:35:30 updated and healthy at 87354f9\n")
    assert update_status(tmp_path)["status"] == "ready"
    with log.open("a", encoding="utf-8") as f:
        f.write("2026-11-27 16:12:00 new version unhealthy (build ok: True): rolling back to 87354f9\n")
    assert update_status(tmp_path)["status"] == "blocked"


def test_gate_split_survives_an_account_with_no_entries_yet(tmp_path):
    """2026-11-26 evening review: a new rules version opened an empty account; concatenating its empty gate table made the
    abstain column object-typed, ~True became -2, and the integrity step (and the brain after it) failed with a KeyError."""
    import pandas as pd
    from nseql.screening import integrity as I
    from tests.screening.test_integrity import _account
    exp = tmp_path / "exp"
    _account(exp / "screening" / "live_g_v12", 21, {"rules_version": "1.2"})
    empty = exp / "screening" / "live_g_v14"
    empty.mkdir(parents=True)
    import shutil, json
    shutil.copy(exp / "screening" / "live_g_v12" / "screening.sqlite", empty / "screening.sqlite")
    import sqlite3
    con = sqlite3.connect(empty / "screening.sqlite")
    for t in ("paper_fills", "paper_orders", "signals", "journal"):
        try:
            con.execute(f"DELETE FROM {t}")
        except sqlite3.OperationalError:
            pass
    con.commit(); con.close()
    (empty / "live.json").write_text(json.dumps({"live_from": "2026-11-26T19:35:00", "symbols": [], "capital": 100000, "start_cash": 100000,
                                                 "rules_version": "1.4"}))
    rep = I.report(exp)                                                  # used to raise KeyError
    h = next(x for x in rep["hypotheses"] if x["id"] == "H-ABSTAIN")
    assert h.get("status") and "confirmatory" in h                        # evaluated, not crashed


def test_volume_profile_keeps_a_bar_at_the_days_high():
    import numpy as np, pandas as pd
    from nseql.screening import market_structure as M
    m1 = pd.DataFrame({"low": [100.0, 101.0, 102.0], "high": [101.0, 102.0, 102.0], "volume": [10.0, 10.0, 50.0]})
    with np.errstate(all="raise"):                                       # 0/0 used to raise here
        p = M.profile(m1, bins=4)
    assert p is not None and p["poc"] >= 101.5                           # the 50-share bar at the high is counted


def test_overwriting_a_dataset_with_read_only_raw_files(tmp_path, monkeypatch):
    """2026-11-26 on Windows: a retried history import could not replace the partial dataset because raw files are kept
    read-only (PermissionError). Overwrite now makes them writable first. Windows' refusal is simulated here."""
    import os, shutil, stat
    import pandas as pd
    from nseql.data import store as S
    def make():
        w = S.DatasetWriter(tmp_path, "d", description="t", source="t", licence="t", synthetic=True, overwrite=True)
        raw = tmp_path / "r.json"; raw.write_text("{}"); w.add_raw(raw)
        w.write_bars("AAA", "1m", pd.DataFrame({"ts": [pd.Timestamp("2026-11-26 09:16")], "open": [1.0], "high": [1.0], "low": [1.0],
                                                "close": [1.0], "volume": [1]}))
        return w.finish()
    make()
    ro = [p for p in (tmp_path / "d" / "raw").iterdir()]
    assert ro and not os.access(ro[0], os.W_OK) or not (os.stat(ro[0]).st_mode & stat.S_IWUSR)
    real_unlink = os.unlink
    def windows_unlink(path, *a, **k):                       # Windows: a read-only file cannot be deleted
        if not (os.stat(path, dir_fd=k.get("dir_fd")).st_mode & stat.S_IWUSR):
            raise PermissionError(5, "Access is denied", str(path))
        return real_unlink(path, *a, **k)
    monkeypatch.setattr(os, "unlink", windows_unlink)
    make()                                                   # used to raise PermissionError
    assert (tmp_path / "d").exists()


def test_data_fingerprint_hashes_observations_not_labels():
    """Review of 76d019b, reproduced: study fingerprints hashed source, dates and symbols, so a corrected candle kept
    the same fingerprint. The fingerprint now covers every value."""
    import pandas as pd
    from nseql.screening import validation_protocol as V
    a = pd.DataFrame({"ts": pd.to_datetime(["2026-11-26 09:16", "2026-11-26 09:17"]), "close": [100.0, 101.0], "volume": [5, 6]})
    b = a.copy(); b.loc[1, "close"] = 101.05                                        # one corrected price
    assert V.data_fingerprint({"X": a}) == V.data_fingerprint({"X": a.copy()})
    assert V.data_fingerprint({"X": a}) != V.data_fingerprint({"X": b})
    assert V.data_fingerprint({"X": a}) != V.data_fingerprint({"Y": a})



def test_forward_b0_is_reported_next_to_b(tmp_path):
    from nseql.screening import brain as B
    from tests.screening.test_integrity import _account
    exp = tmp_path / "exp"
    inc = _account(exp / "screening" / "live_f_v14", 21, {"rules_version": "1.4"})
    _account(exp / "screening" / "live_f_v14_shadow_B0_bc-1_1_x21", 24, {"shadow": "B0"})
    assert B.shadow_forward(exp, inc, "B") is None                                   # no B folder: nothing invented
    b0 = B.shadow_forward(exp, inc, "B0")
    assert b0["account"].endswith("_shadow_B0_bc-1_1_x21") and b0["reading"] == "too few sessions"


def test_variant_b_abstains_when_a_mandatory_gate_fails():
    """Review of 76d019b: B mostly tested smaller positions. B now applies the brain's uncertainty gates at the decision
    minute; live rules leave it off."""
    import numpy as np
    from types import SimpleNamespace
    from nseql.screening import brain_comparison as BC
    from nseql.screening.execution import PortfolioRules, Executor
    assert BC.rules("B", 100_000).uncertainty_gates and not PortfolioRules.live(100_000).uncertainty_gates
    est = {"mu": np.array([0.001, -0.001])}
    alloc = SimpleNamespace(ev_n=np.array([12.0, 12.0]), cfg=SimpleNamespace(min_trades=5))
    x = SimpleNamespace(gate_ctx={"fresh": True, "complete": True, "familiar": None}, alloc=alloc)
    assert Executor._gate_fail(x, 0, {"score": 3.0}, est) == ""                       # unknown gates do not block
    assert Executor._gate_fail(x, 1, {}, est) == "no positive expected edge"          # 12 trades of negative evidence
    alloc.ev_n = np.array([0.0, 2.0])                                                 # too few trades: edge unknown, explores
    assert Executor._gate_fail(x, 1, {}, est) == ""
    x.gate_ctx = {"fresh": True, "complete": False, "familiar": False}
    assert Executor._gate_fail(x, 0, {"score": 3.0}, est) == "incomplete data; unfamiliar market conditions"


def test_repeated_holdout_looks_spend_alpha():
    """Review of 76d019b: the growing holdout was re-tested at full alpha on every run (optional stopping). Looks under
    the same definitions now spend alpha/2^k; the total stays below alpha. A planted real effect is still found on look 1."""
    from nseql.screening import validation_protocol as V
    assert V.look_alpha(1) == V.ALPHA / 2 and V.look_alpha(3) == V.ALPHA / 8
    assert sum(V.look_alpha(k) for k in range(1, 60)) <= V.ALPHA


def test_research_priority_is_in_one_unit():
    """Review of 76d019b, reproduced: priority multiplied rupees, return x count, shares and bare constants. Now every
    question is bps of capital per session x P(true) / sessions needed; unmeasured benefits are flagged, not invented."""
    from nseql.screening import research_agenda as RA
    know = {"K-PATTERN-x": {"id": "K-PATTERN-x", "status": "unverified hypothesis", "statement": "Lost on early entries. Proposed test: no entries before 09:46",
                            "evidence": {"trades": 7, "days": 1, "lost_inr": -372}}}
    opp = {"gate_review": [{"reason": "churn limits", "decision": "refused", "avg_30min_net": 0.001, "setups": 1899}]}
    qs = RA.questions({"biases": [], "critic": [{"check": "best session", "survives": False, "detail": "d"}]}, {"capital": 100_000}, opp, None, None, know)
    by = {q["topic"]: q for q in qs}
    p = by["K-PATTERN-x"]
    assert p["benefit_measured"] and abs(p["benefit_bps_per_session"] - 37.2) < 1e-6            # Rs 372 / 1 day / Rs 1 lakh
    assert abs(p["priority"] - 37.2 * p["p_true"] / 20) < 1e-4
    g = by["gate:churn limits"]
    assert abs(g["benefit_bps_per_session"] - 10 * 0.001 * 0.10 * 1e4) < 1e-6 and g["p_true"] < 0.6
    c = by["critic:best session"]
    assert not c["benefit_measured"] and c["benefit_bps_per_session"] == RA.DEFAULT_BENEFIT_BPS
    assert all(q["units"].startswith("priority = bps/session") for q in qs)


def test_dataset_overwrite_archives_the_version_completed_research_cites(tmp_path):
    """Review of 76d019b, reproduced: overwrite=True deleted the previous dataset, so a report citing its content_hash
    could not be reproduced. The previous complete version is archived by hash; publication is atomic (staging + rename)."""
    import pandas as pd
    from nseql.data import store as S
    def make(px):
        w = S.DatasetWriter(tmp_path, "m", description="t", source="t", licence="t", synthetic=True, overwrite=True)
        w.write_bars("AAA", "1m", pd.DataFrame({"ts": [pd.Timestamp("2026-11-26 09:16")], "open": [px], "high": [px], "low": [px],
                                                "close": [px], "volume": [1]}))
        return w.finish()
    a = make(100.0)
    b = make(101.0)
    assert a.manifest.content_hash != b.manifest.content_hash
    old = S.dataset_version(tmp_path, "m", a.manifest.content_hash)
    assert old is not None and float(old.bars("AAA", "1m").close.iloc[0]) == 100.0            # still reproducible
    assert float(S.dataset_version(tmp_path, "m", b.manifest.content_hash).bars("AAA", "1m").close.iloc[0]) == 101.0
    assert [d.id for d in S.list_datasets(tmp_path)] == ["m"]                                  # archive and staging not listed
    (tmp_path / ".staging-m").mkdir()                                                          # a crashed import's leftover
    c = make(102.0)
    assert float(c.bars("AAA", "1m").close.iloc[0]) == 102.0 and not (tmp_path / ".staging-m").exists()


def test_rca_documents_from_reviews(tmp_path):
    """Operator: always prepare an RCA document. Daily RCA from a review; weekly RCA sorted by day, missing sessions
    shown as missing, older reviews fall back to the ledger-reconciled loss study (never shown as zero trades)."""
    import json
    from nseql.screening import rca_doc as rca
    base = tmp_path / "daily_review"
    new = {"account": "acc", "day": "2026-11-27", "trade_report": {"round_trips": 2, "won": 1, "lost": 1, "net_inr": -50.0, "charges_inr": 20.0,
           "gross_inr": -30.0, "trades": [{"bought": "09:50", "sold": "10:10", "symbol": "TCS", "strategy": "orb 1m", "held_min": 20,
           "net_inr": -60.0, "outcome": "lost", "why": "stop hit"}], "next_time": [{"meaning": "Bought under resistance.", "trades": 1,
           "lost_inr": 60.0, "next_time": "Skip buys near resistance.", "decided_by": "experiment"}]},
           "steps": {"trade_report": {"state": "done"}}, "integrity": {"verdict_plain": "Abstain."}}
    old = {"account": "acc_old", "day": "2026-11-23", "loss_study": {"trades": 5, "net_inr": -100.0, "win_rate": 0.2,
           "reconciliation": {"ledger_round_trips": 5, "ledger_net_inr": -100.0}}, "steps": {}}
    for r in (new, old):
        (base / r["account"] / r["day"]).mkdir(parents=True)
        (base / r["account"] / r["day"] / "review.json").write_text(json.dumps(r))
    d = rca.daily(new)
    assert "−₹50" in d and "Bought under resistance." in d and "Skip buys near resistance." in d and "No rule was changed" in d
    md, label = rca.weekly(tmp_path, "2026-11-27")
    assert label == "2026-W48"
    rows = [l for l in md.splitlines() if l.startswith("| 2026-")]
    assert [r.split(" | ")[0] for r in rows] == ["| 2026-11-23", "| 2026-11-24", "| 2026-11-25", "| 2026-11-26", "| 2026-11-27"]
    assert "5 ¹" in rows[0] and "no review recorded" in rows[1]              # old review: loss-study counts, not zero
    assert "**−₹150**" in md                                                 # week net reconciles across both sources
    paths = rca.write(tmp_path, new, base / "acc" / "2026-11-27")
    assert (base / "acc" / "2026-11-27" / "RCA.md").exists() and paths["weekly"].endswith("2026-W48.md")


def test_premarket_shadow_selection_is_point_in_time_shadow_only_and_judged_against_random(tmp_path):
    """Operator request 2026-11-30. Selection uses only data before the day, is recorded once before the open (after
    09:15 it is marked late and excluded), never reaches trading code, and is compared with the rest AND a random pick."""
    import json, re
    from datetime import datetime
    from pathlib import Path
    import pandas as pd
    from nseql.screening import integrity as I, premarket as PM
    from tests.screening.test_integrity import _account
    exp = tmp_path / "exp"
    acc = _account(exp / "screening" / "live_p_v14", 21, {"rules_version": "1.4"})
    syms = json.loads((acc / "live.json").read_text())["symbols"]
    # daily history: 30 synthetic sessions per stock in a daily dataset
    from nseql.data.store import DatasetWriter
    from nseql.instruments.models import Instrument, Kind
    w = DatasetWriter(tmp_path / "data", "angel_daily", description="t", source="t", licence="t", synthetic=True)
    days = pd.bdate_range("2026-10-01", periods=30)
    for i, s in enumerate(syms):
        px = [100 * (1 + 0.002 * (i - 2)) ** k for k in range(30)]
        w.write_bars(s, "1d", pd.DataFrame({"ts": days + pd.Timedelta(hours=15, minutes=30), "open": px, "high": [p * 1.01 for p in px],
                                            "low": [p * 0.99 for p in px], "close": px, "volume": [1000 + 10 * k for k in range(30)]}))
        w.add_instrument(Instrument(s, Kind.EQ))
    w.finish()
    day = "2026-11-18"
    rec = PM.select(exp, tmp_path / "data", acc, syms, day, now=datetime(2026, 11, 18, 9, 5))
    assert not rec["late"] and len(rec["selected"]) == min(PM.K, len(syms)) and len(rec["placebo"]) == len(rec["selected"])
    assert rec["selected"][0] == max(rec["inputs"], key=lambda r: r["score"])["symbol"]
    assert all(r["last_session"] < day for r in rec["inputs"])                     # only sessions before the day
    again = PM.select(exp, tmp_path / "data", acc, syms, day, now=datetime(2026, 11, 18, 11, 0))
    assert again["decided_at"] == rec["decided_at"]                                 # one decision per day, never overwritten
    late = PM.select(exp, tmp_path / "data", acc, syms, "2026-11-17", now=datetime(2026, 11, 17, 9, 40))
    assert late["late"]                                                             # after the open: not evidence
    ev = PM.evaluate_day(exp, acc, day)
    assert ev is not None and ev["selected_move"] is not None and ev["placebo_move"] is not None
    sm = PM.summary(exp)
    assert sm["late_excluded"] == 0 and sm["selected_vs_others"]["sessions"] <= 1   # one session: no reading
    base = Path(I.__file__).parent
    for f in I.TRADING_SOURCES:                                                     # shadow only: trading never imports it
        assert not re.search(r"premarket", (base / f).read_text()), f


def test_rca_reports_data_quality_from_the_account_store(tmp_path):
    """A day with many late candles / catch-up minutes is flagged as a data-quality day in its RCA."""
    from nseql.screening import rca_doc
    from tests.screening.test_integrity import _account
    exp = tmp_path / "exp"
    acc = _account(exp / "screening" / "live_q_v14", 21, {"rules_version": "1.4"})
    import sqlite3
    con = sqlite3.connect(acc / "screening.sqlite")
    con.execute("UPDATE cycles SET mode='catch-up' WHERE minute LIKE '2026-11-17T10:%'")
    con.execute("UPDATE events SET late=1 WHERE ts LIKE '2026-11-17T11:%'")
    con.commit(); con.close()
    dq = rca_doc.data_quality(acc, "2026-11-17")
    assert dq["catch_up"] >= 50 and dq["late_bars"] >= 100 and dq["minutes"] > 300
    sec = rca_doc.data_section(dq)
    assert "catch-up" in sec and "data-quality day" in sec
    assert "data-quality day" not in rca_doc.data_section(rca_doc.data_quality(acc, "2026-11-16"))
    con = sqlite3.connect(acc / "screening.sqlite")             # 2026-11-30: refused candles are reported, with their times
    con.execute("INSERT INTO event_quarantine VALUES ('SYN001','2026-11-17T15:21:00',1,1,1,1,9e6,'live',0,"
                "'suspect: volume 9,000,000 looks like the session''s running total')")
    con.commit(); con.close()
    dq = rca_doc.data_quality(acc, "2026-11-17")
    assert dq["quarantined"] == 1 and dq["suspect"] == 1 and dq["quarantine_from"] == "15:21"
    assert "1 candles refused** (1 suspicious" in rca_doc.data_section(dq)
