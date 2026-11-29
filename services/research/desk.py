"""Head of Desk (phase "Autonomous edge discovery", 2026-11-29): the research scheduler that connects the scout, the
verifier and the existing ResearchLoop into one persistent, resumable workflow.

Task kinds (stored in the Registry's desk_tasks table, so a restart resumes where it stopped):
  plan      choose the next research topic: the least-searched topic, re-searched only after RESEARCH_AGAIN_DAYS
  scout     search the open sources for the topic, store every source record, extract knowledge cards, deduplicate them
            semantically against everything already researched, queue the complete and new ones
  research  check data availability, verify the implementation independently (verify.py), then evaluate through the
            existing ResearchLoop (development, validation, audit, risk, at most one sealed look) and record the outcome
            on the card; a failed verification stops it before any backtest result is believed
Research yields to market-data collection and paper trading: `busy()` true means no task starts.
Nothing here can place orders, change risk limits or touch the live account.
"""
from __future__ import annotations

import json
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from nseql.research import scout as SC
from nseql.research import verify as VF
from nseql.research.registry import Registry

RESEARCH_AGAIN_DAYS = 30
MAX_ATTEMPTS = 2
MIN_SESSIONS = 300                   # daily rules need SMA(200) warm-up plus development / validation / sealed windows


class HeadOfDesk:
    def __init__(self, registry: Registry, data_dir: Path, experiments_dir: Path, dataset_id: str, *, get: Callable = SC._http_get,
                 busy: Callable[[], bool] = lambda: False, budget=None, per_source: int = 8, log=print):
        self.reg, self.data_dir, self.exp_dir, self.dataset_id = registry, Path(data_dir), Path(experiments_dir), dataset_id
        self.get, self.busy, self.budget, self.per_source, self.log = get, busy, budget, per_source, log

    # ------------------------------------------------------------------ planning
    def plan(self) -> dict:
        searched = self.reg.get("desk:searched", {}) or {}
        now = datetime.now()
        due = [t for t in SC.TOPICS if t not in searched
               or datetime.fromisoformat(searched[t]["at"]) < now - timedelta(days=RESEARCH_AGAIN_DAYS)]
        if not due:
            return {"topic": None, "why": f"every topic was searched in the last {RESEARCH_AGAIN_DAYS} days"}
        topic = min(due, key=lambda t: (searched.get(t, {}).get("n", 0), t))
        return {"topic": topic, "why": "least-searched topic" if topic in searched else "not searched yet"}

    # ------------------------------------------------------------------ scouting
    def scout(self, topic: str) -> dict:
        q = SC.TOPICS[topic]
        found, errors = [], []
        for fn in (SC.search_arxiv, SC.search_openalex):
            try:
                found += fn(q, self.per_source, self.get)
            except Exception as e:      # noqa: BLE001 - a source being down is a result, not a crash
                errors.append(f"{fn.__name__}: {e}")
        new_sources = sum(self.reg.add_source(r) for r in found)
        cards = {"complete": 0, "incomplete": 0, "duplicate": 0, "flagged": sum(1 for r in found if r.get("flags"))}
        queued = []
        for r in found:
            for m in SC.extract(r):
                c = SC.card(r, m)
                cid = "CARD-" + r["id"][4:] + "-" + m["mechanism"].replace(" ", "_")[:24]
                spec = SC.to_spec(c, r) if m["status"] == "complete" else None
                sh = spec.semantic_hash() if spec else None
                owner = self.reg.semantic_owner(sh) if sh else None
                if self.reg.add_card(cid, c, sh, duplicate_of=owner["id"] if owner else None):
                    kind = "duplicate" if owner else m["status"]
                    cards["duplicate" if owner else m["status"]] += 1
                    if spec is not None and not owner:
                        queued.append(self.reg.add_task("research", {"card": cid, "spec": spec.model_dump()}))
                    self.log(f"card {cid}: {kind} ({m['mechanism']}) from {r['provider']} {r['url']}")
        searched = self.reg.get("desk:searched", {}) or {}
        searched[topic] = {"at": datetime.now().isoformat(timespec="seconds"), "n": searched.get(topic, {}).get("n", 0) + 1}
        self.reg.put("desk:searched", searched)
        return {"topic": topic, "query": q, "sources": len(found), "new_sources": new_sources, "cards": cards,
                "queued_research_tasks": queued, "source_errors": errors}

    def submit(self, spec, claim: str, origin: str, source_rule: str, interpretation: str) -> str:
        """An operator-supplied methodology enters the same pipeline, labelled as such (never counted as discovery)."""
        sid = "SRC-" + __import__("hashlib").sha256(origin.encode()).hexdigest()[:12]
        src = {"id": sid, "provider": "operator", "kind": "operator-supplied", "url": None, "title": spec.id, "authors": [],
               "published": None, "retrieved_at": datetime.now().isoformat(timespec="seconds"), "venue": None,
               "licence": "n/a", "query": None, "flags": []}
        self.reg.add_source(src)
        m = {"mechanism": spec.family + ": " + spec.id, "status": "complete", "missing": [], "source_rule": source_rule,
             "interpretation": interpretation, "claims": [claim]}
        c = SC.card(src, m)
        cid = "CARD-OP-" + spec.id
        owner = self.reg.semantic_owner(spec.semantic_hash())
        if self.reg.add_card(cid, c, spec.semantic_hash(), duplicate_of=owner["id"] if owner else None) and not owner:
            self.reg.add_task("research", {"card": cid, "spec": spec.model_dump()})
        return cid

    # ------------------------------------------------------------------ research
    def research(self, card_id: str, spec_dict: dict) -> dict:
        from nseql.contracts.spec import StrategySpec
        from nseql.data.store import Dataset
        from nseql.research.loop import ResearchBudget, ResearchLoop
        spec = StrategySpec(**spec_dict)
        ds = Dataset(self.data_dir / self.dataset_id)
        syms = ds.symbols(spec.interval)
        sessions = ds.bars(syms[0], spec.interval).ts.dt.normalize().nunique() if syms else 0
        if not syms or sessions < MIN_SESSIONS:
            self.reg.update_card(card_id, research_status="blocked: data", card_update={"independent_status": "not testable yet",
                                 "data_check": f"{len(syms)} symbols, {sessions} sessions of {spec.interval} bars (needs {MIN_SESSIONS})"})
            return {"card": card_id, "status": "blocked: data"}
        b = ds.bars(syms[0], spec.interval)
        v = VF.verify(spec, self.data_dir, self.dataset_id, syms[:4], str(b.ts.iloc[0].date()), str(b.ts.iloc[-1].date()),
                      out_dir=self.exp_dir / "desk_verify", pool=syms[:50])
        if not v["ok"]:
            inconclusive = any(c.get("inconclusive") for c in v["checks"])
            self.reg.update_card(card_id, research_status="verification inconclusive" if inconclusive else "verification failed",
                                 card_update={"independent_status": "implementation not verified", "verification": v})
            return {"card": card_id, "status": "verification inconclusive" if inconclusive else "verification failed", "verification": v}
        loop = ResearchLoop(self.data_dir, self.exp_dir, self.reg, dataset_id=self.dataset_id,
                            budget=self.budget or ResearchBudget(max_iterations=1, max_backtests=60, walk_forward=False, max_sealed_evaluations=1))
        res = loop.evaluate_spec(spec, f"desk: {card_id}")
        status = {"promoted_to_paper_candidate": "paper candidate (not approved)", "rejected_on_sealed": "rejected on sealed holdout",
                  "advance_to_sealed": "passed validation; sealed look pending"}.get(res["decision"], res["decision"])
        self.reg.update_card(card_id, research_status=status, hypothesis_id=spec.id, card_update={
            "independent_status": status, "verification": v, "experiment_id": res.get("experiment_id"),
            "dataset": res.get("dataset"), "synthetic_data": res.get("synthetic"),
            "evidence": {"dev_sharpe": res.get("dev_sharpe"), "validation_sharpe": res.get("validation_sharpe"), "reasons": res.get("reasons")}})
        return {"card": card_id, "status": status, "decision": res["decision"], "reasons": res.get("reasons"),
                "experiment_id": res.get("experiment_id"), "synthetic": res.get("synthetic")}

    # ------------------------------------------------------------------ the scheduler
    def _ready(self) -> list[dict]:
        done = {t["id"] for t in self.reg.tasks("done")}
        return [t for t in self.reg.tasks("queued") if not t["depends_on"] or t["depends_on"] in done]

    def retry_failed(self) -> int:
        """Requeue failed tasks (after a fix). Their earlier error stays in the audit log."""
        n = 0
        for t in self.reg.tasks("failed"):
            self.reg.audit("head_of_desk", "TASK_RETRIED", task=t["id"], previous=t["result"])
            self.reg._x("UPDATE desk_tasks SET status = 'queued', attempts = 0 WHERE id = ?", (t["id"],))
            n += 1
        return n

    def run(self, max_tasks: int = 10) -> dict:
        """Run up to max_tasks ready tasks; always leaves a next 'plan' task queued so research continues tomorrow."""
        ran = []
        for t in self.reg.tasks("running"):                 # a crash mid-task: requeue (resumable)
            self.reg.set_task(t["id"], "queued" if t["attempts"] < MAX_ATTEMPTS else "failed",
                              {"error": "interrupted"} if t["attempts"] >= MAX_ATTEMPTS else None)
        if not self.reg.tasks("queued"):
            self.reg.add_task("plan", {})
        while len(ran) < max_tasks:
            if self.busy():
                ran.append({"paused": "market session: research yields to data collection and paper trading"})
                break
            ready = self._ready()
            if not ready:
                break
            t = ready[0]
            self.reg.set_task(t["id"], "running")
            try:
                if t["kind"] == "plan":
                    out = self.plan()
                    if out["topic"]:
                        self.reg.add_task("scout", {"topic": out["topic"], "why": out["why"]})
                elif t["kind"] == "scout":
                    out = self.scout(t["payload"]["topic"])
                    self.reg.add_task("plan", {})               # the next topic, after this topic's research tasks
                elif t["kind"] == "research":
                    out = self.research(t["payload"]["card"], t["payload"]["spec"])
                else:
                    out = {"error": f"unknown task kind {t['kind']}"}
                self.reg.set_task(t["id"], "done", out)
                ran.append({"task": t["id"], "kind": t["kind"], "result": out})
            except Exception as e:      # noqa: BLE001 - recorded, retried once, never silently dropped
                err = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]}
                self.reg.set_task(t["id"], "queued" if t["attempts"] + 1 < MAX_ATTEMPTS else "failed", err)
                ran.append({"task": t["id"], "kind": t["kind"], "failed": err["error"]})
        return {"ran": ran, "report": report(self.reg)}


def report(reg: Registry) -> dict:
    """The desk's daily / weekly report from stored records only."""
    cards = reg.cards(500)
    by: dict[str, int] = {}
    for c in cards:
        by[c["research_status"]] = by.get(c["research_status"], 0) + 1
    tasks = reg.tasks(limit=1000)
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "sources": len(reg.sources(10_000)),
            "cards": len(cards), "cards_by_status": by,
            "tasks": {s: sum(1 for t in tasks if t["status"] == s) for s in ("queued", "running", "done", "failed")},
            "researched": [{"card": c["id"], "mechanism": c["mechanism"], "source": c["card"]["source"]["url"],
                            "title": c["card"]["source"]["title"], "status": c["research_status"],
                            "synthetic_data": c["card"].get("synthetic_data"), "hypothesis": c.get("hypothesis_id")}
                           for c in cards if c["research_status"] not in ("incomplete", "duplicate", "queued")],
            "next": next((t["kind"] + (f" {t['payload'].get('topic')}" if t["payload"].get("topic") else "")
                          for t in reg.tasks("queued")), None),
            "note": "external claims are hypotheses; a result on synthetic data says nothing about NSE"}
