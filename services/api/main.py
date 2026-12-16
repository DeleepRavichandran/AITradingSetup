"""HTTP API for the dashboard. Every page of the web app reads from these endpoints; there is
no static demo data anywhere in the UI.

Auth is mandatory. The service refuses to start without NSEQL_API_TOKEN (>= 24 characters); every
/api route except the bare liveness probe requires `Authorization: Bearer <token>`.
  operator  NSEQL_API_TOKEN      everything
  viewer    NSEQL_VIEWER_TOKEN   optional, read-only (GET); writes are refused and audited
The only unauthenticated mode is NSEQL_ALLOW_INSECURE_LOCAL=true, which answers loopback
clients only (and refuses requests forwarded from elsewhere) — for one person on one machine.
"""

import hmac
import json
import re
import os
import shutil
import threading
import sqlite3
import time
import uuid
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from nseql import __version__
from nseql.agents import analyst, llm as llm_mod
from nseql.brain.service import BrainService
from nseql.backtester.engine import Allocation
from nseql.backtester.runner import BacktestConfig, StrategyRef, code_version, run_backtest
from nseql.config import get_settings
from nseql.contracts.artifacts import AGENTS
from nseql.data.events import EventStore
from nseql.data.fixtures import FIXTURE_ID, ensure_fixture
from nseql.data.quality import dataset_quality
from nseql.data.store import Dataset, list_datasets
from nseql.execution.brokers.stubs import AngelOneSmartAPI, Upstox
from nseql.execution.brokers.zerodha import ZerodhaKite
from nseql.execution.gate import COMPLIANCE_ITEMS, LiveGate
from nseql.instruments import structure
from nseql.notify.whatsapp import WhatsAppNotifier
from nseql.notify import alerts as alerts_mod
from nseql.notify.telegram import Notifiers, TelegramNotifier
from nseql.paper.feed import KiteDailyFeed, ReplayFeed
from nseql.paper.scheduler import PaperScheduler
from nseql.paper.store import SessionStore
from nseql.paper.session import ManualBook, PaperSession
from nseql.research import sandbox, validation as V
from nseql.research.loop import ResearchBudget, ResearchLoop, get_partition
from nseql.research.registry import Registry
from nseql.risk import portfolio as pf
from nseql.risk.limits import KillSwitch, RiskLimits
from nseql.strategies import registry as strategy_registry

MIN_TOKEN_LENGTH = 24
LOOPBACK = {"127.0.0.1", "::1", "localhost"}

FEATURES = [
    ("Event-driven backtester (equities, futures, options, multi-leg)", "IMPLEMENTED", "tested on synthetic fixtures"),
    ("Dated NSE charge schedule", "IMPLEMENTED", "entries before 2023 are flagged unverified; see DATA_PROVENANCE.md"),
    ("Synthetic fixture dataset", "IMPLEMENTED", "explicitly labelled; not market data"),
    ("NSE bhavcopy / CSV import", "IMPLEMENTED", "parsers tested on layout samples; no real exchange file imported here"),
    ("Import of an authorised real NSE dataset", "BLOCKED", "needs files the operator is licensed to use"),
    ("Kite historical-data adapter", "UNVERIFIED", "mock-tested; needs credentials"),
    ("Angel One SmartAPI: automatic login, history, 1-minute polling", "UNVERIFIED",
     "mock-tested only; real-service verification needs the operator's credentials (nseql angel-verify)"),
    ("TradingView chart-export import", "IMPLEMENTED", "manual exports only; no TradingView API exists"),
    ("AI research loop (9 agents, sandboxed code)", "IMPLEMENTED", "LLM optional; deterministic agents by default"),
    ("LLM-backed inventor / analyst", "UNVERIFIED", "needs ANTHROPIC_API_KEY; stub-tested"),
    ("Walk-forward, bootstrap, DSR, sealed out-of-sample", "IMPLEMENTED", ""),
    ("Portfolio simulation on one shared ledger", "IMPLEMENTED", "library strategies only"),
    ("Learning Brain: episodic/semantic memory, procedural and meta-learning, regime eligibility", "IMPLEMENTED",
     "benchmarked; memory has NOT yet shown a reliable out-of-sample improvement — see docs/LEARNING_BRAIN.md"),
    ("High-throughput screening of 49,728 configurations", "IMPLEMENTED", "local process pool; a distributed queue backend is not implemented"),
    ("Controlled self-modification with human promotion and automatic rollback", "IMPLEMENTED", "policy-level changes only; no code self-modification"),
    ("Paper trading on replayed data", "IMPLEMENTED", "replay, not a live market; sessions persist across restarts"),
    ("Unattended end-of-day paper trading (Kite daily candles + scheduler)", "UNVERIFIED", "mock-tested; needs Kite credentials and a daily login"),
    ("Authorised real-time streaming feed", "BLOCKED", "needs broker credentials and a data entitlement; WebSocket/tick adapter not written"),
    ("Live 1-minute market data", "UNVERIFIED", "Angel One completed-candle polling, mock-tested; no WebSocket/tick streaming adapter"),
    ("One-minute screening loop (intraday + swing, up to 50,000 configurations)", "IMPLEMENTED",
     "verified on replayed and synthetic data; realistic fills and one shared portfolio"),
    ("Command Deck (voice, camera, actions, news)", "IMPLEMENTED", "browser speech services; news from public RSS feeds"),
    ("Vega copilot: evidence-grounded answers on every page", "IMPLEMENTED", "deterministic queries of the lab's records with evidence links; no language model"),
    ("Strategy Universe: aggregation, paging and per-configuration dossiers", "IMPLEMENTED", "minute-loop configurations; historical backtest per configuration not linked yet"),
    ("Investment planning: SIP, step-up SIP, lump sum, SWP, STP, goals, XIRR", "IMPLEMENTED", "projections at user-assumed returns; historical SIP on imported NAVs"),
    ("Mutual-fund NAV import and analytics (AMFI files)", "UNVERIFIED", "parser tested on the documented layouts; no real AMFI file imported here"),
    ("Positional, long-term equity, ETF, futures and options workspaces", "NOT IMPLEMENTED", "backtester supports FUT/OPT on synthetic data; no real data, no workspaces"),
    ("Fundamentals, valuation, earnings, macro indicators", "NOT IMPLEMENTED", "no licensed data source"),
    ("Live order routing", "DISABLED", "gate closed by default; Kite adapter mock-tested only"),
    ("Upstox / Angel One order routing", "NOT IMPLEMENTED", "interface stubs; live trading is disabled anyway"),
    ("WhatsApp notifications", "UNVERIFIED", "mock-tested; needs WhatsApp Business Cloud API credentials"),
    ("News / event store", "IMPLEMENTED", "ingestion + point-in-time queries; ships with no content"),
    ("Currency / commodity / interest-rate derivatives", "NOT IMPLEMENTED", "instrument kinds exist; no adapters or fixtures"),
    ("Tick / sub-minute simulation", "NOT IMPLEMENTED", "bar-based only; 1-minute bars cannot reproduce tick-level scalping"),
    ("PostgreSQL / TimescaleDB / Redis / MLflow", "NOT IMPLEMENTED", "SQLite + Parquet are used; migration path in ARCHITECTURE.md"),
]


class State:
    def __init__(self):
        self.settings = get_settings()
        self.data_dir = self.settings.data_dir
        self.exp_dir = self.settings.experiments_dir
        self.exp_dir.mkdir(parents=True, exist_ok=True)
        self.registry = Registry(self.settings.registry_path)
        self.kill = KillSwitch(self.exp_dir / "kill_switch.json")      # survives restarts
        self.notifier = Notifiers({"telegram": TelegramNotifier.from_env(), "whatsapp": WhatsAppNotifier.from_env()})
        self.gate = LiveGate(self.exp_dir / "approvals", self.exp_dir / "compliance.json", self.kill, self.settings)
        self.events = EventStore(self.exp_dir / "events.sqlite")
        self.jobs: dict[str, dict] = {}
        self.sessions: dict[str, PaperSession] = {}
        self.store = SessionStore(self.exp_dir / "paper")
        self.brain = BrainService(self.exp_dir, self.data_dir)
        self.session_meta: dict[str, dict] = {}
        self.restore_errors: dict[str, str] = {}
        self.started = time.time()
        self.lock = threading.Lock()
        if os.environ.get("NSEQL_AUTO_FIXTURE", "true").lower() == "true":
            ensure_fixture(self.data_dir)

    def dataset(self, dataset_id: str) -> Dataset:
        p = self.data_dir / dataset_id
        if "/" in dataset_id or ".." in dataset_id or not (p / "manifest.json").exists():
            raise HTTPException(404, f"dataset '{dataset_id}' not found")
        return Dataset(p)

    def notify(self, event: str, text: str) -> None:
        self.notifier.send(event, text)
        self.registry.audit("notifier", "NOTIFICATION", event=event, text=text[:300], delivered=self.notifier.log[-1]["ok"])

    def job(self, kind: str, fn, **meta) -> dict:
        jid = f"job_{uuid.uuid4().hex[:10]}"
        j = {"id": jid, "kind": kind, "status": "running", "started": datetime.now().isoformat(timespec="seconds"),
             "finished": None, "meta": meta, "progress": [], "result": None, "error": None}
        self.jobs[jid] = j

        def run():
            try:
                j["result"] = fn(j)
                j["status"] = "done"
            except Exception as e:  # surfaced to the UI, never swallowed
                j["status"], j["error"] = "failed", f"{type(e).__name__}: {e}"
            j["finished"] = datetime.now().isoformat(timespec="seconds")
        threading.Thread(target=run, daemon=True).start()
        return j


def create_app() -> FastAPI:
    st = State()
    token = st.settings.api_token
    viewer_token = os.environ.get("NSEQL_VIEWER_TOKEN") or None
    insecure_local = os.environ.get("NSEQL_ALLOW_INSECURE_LOCAL", "").lower() == "true"
    if token and insecure_local:
        raise RuntimeError("set NSEQL_API_TOKEN or NSEQL_ALLOW_INSECURE_LOCAL=true, not both")
    if not token and not insecure_local:
        raise RuntimeError("NSEQL_API_TOKEN is required. The API does not start unauthenticated. For a single-user machine "
                           "only, NSEQL_ALLOW_INSECURE_LOCAL=true serves loopback clients without a token.")
    for name, value in (("NSEQL_API_TOKEN", token), ("NSEQL_VIEWER_TOKEN", viewer_token)):
        if value and len(value) < MIN_TOKEN_LENGTH:
            raise RuntimeError(f"{name} must be at least {MIN_TOKEN_LENGTH} characters")
    if token and viewer_token and hmac.compare_digest(token, viewer_token):
        raise RuntimeError("NSEQL_VIEWER_TOKEN must differ from NSEQL_API_TOKEN")
    app = FastAPI(title="NSE AI Quant Lab", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def _slow_requests(request: Request, call_next):
        """Any request over 2 s is written to the log with its duration, so a slow page names its cause."""
        t0 = time.perf_counter()
        resp = await call_next(request)
        dt = time.perf_counter() - t0
        if dt > 2.0:
            print(f"[slow] {datetime.now():%H:%M:%S} {request.method} {request.url.path} {dt:.1f} s", flush=True)
        return resp
    app.state.st = st
    origins = [o for o in os.environ.get("NSEQL_CORS_ORIGINS", "http://localhost:3000").split(",") if o]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    def auth(request: Request):
        """Two roles. operator: everything. viewer: read-only (GET). Anything else: refused."""
        if insecure_local:
            hops = [request.client.host if request.client else "", *(h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip())]
            if not all(h in LOOPBACK for h in hops):
                raise HTTPException(403, "this server runs in insecure local mode and only answers loopback clients; "
                                         "set NSEQL_API_TOKEN to use it from another machine")
            request.state.role = "operator"
            return
        got = request.headers.get("authorization", "").removeprefix("Bearer ").strip() or request.headers.get("x-api-key", "")
        if hmac.compare_digest(got.encode(), token.encode()):
            request.state.role = "operator"
        elif viewer_token and hmac.compare_digest(got.encode(), viewer_token.encode()):
            request.state.role = "viewer"
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                st.registry.audit("viewer", "FORBIDDEN_WRITE", method=request.method, path=request.url.path)
                raise HTTPException(403, "this is a read-only token; the action needs the operator token")
        else:
            raise HTTPException(401, "invalid or missing API token")

    # interactive docs and the schema are disabled: they would be served without the auth dependency
    api = FastAPI(dependencies=[Depends(auth)], docs_url=None, redoc_url=None, openapi_url=None)
    reg = st.registry

    def clean(o):
        """JSON-safe: NaN/inf -> None, numpy scalars -> python."""
        if isinstance(o, dict):
            return {str(k): clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        if isinstance(o, (np.floating, float)):
            return None if (o != o or o in (float("inf"), float("-inf"))) else float(o)
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, (pd.Timestamp, datetime)):
            return str(o)
        return o

    def run_dir(run_id: str) -> Path:
        r = reg.run(run_id)
        if not r or not r.get("path") or not Path(r["path"]).exists():
            raise HTTPException(404, f"no stored artefacts for run '{run_id}'")
        return Path(r["path"])

    # ------------------------------------------------------------------ system
    @app.get("/api/health")
    def health():
        return {"status": "ok", "auth_required": not insecure_local}

    @api.get("/system")
    def system(request: Request):
        du = shutil.disk_usage(st.exp_dir)
        return clean({
            "auth": {"mode": "insecure-local" if insecure_local else "token", "role": request.state.role,
                     "viewer_token_configured": bool(viewer_token)},
            "version": __version__, "code_version": code_version(), "uptime_seconds": round(time.time() - st.started),
            "live_trading_enabled": st.settings.live_trading_enabled, "auth_required": not insecure_local,
            "llm": {"configured": llm_mod.credentials_present(), "model": llm_mod.MODEL},
            "sandbox": {"network_namespace": sandbox.isolation_status()[0], "detail": sandbox.isolation_status()[1], **sandbox.SandboxLimits().__dict__},
            "kill_switch": {"engaged": st.kill.engaged, "reason": st.kill.reason},
            "counts": {"runs": len(reg.runs(limit=100000)), "hypotheses": sum(h["origin"] != "system" for h in reg.hypotheses(100000)), "lessons": len(reg.lessons(100000)),
                       "experiments": len(reg.experiments(100000)), "paper_sessions": len(st.sessions), "trials_for_dsr": reg.trial_count(),
                       "jobs_running": sum(j["status"] == "running" for j in st.jobs.values())},
            "storage": {"experiments_dir": str(st.exp_dir), "data_dir": str(st.data_dir), "disk_free_gb": round(du.free / 1e9, 1),
                        "registry_mb": round(st.settings.registry_path.stat().st_size / 1e6, 2)},
            "datasets": [d.id for d in list_datasets(st.data_dir)],
            "features": [{"feature": f, "status": s, "note": n} for f, s, n in FEATURES],
            "notifications": st.notifier.status(),
        })

    @api.get("/audit")
    def audit(limit: int = 300):
        return reg.audit_entries(limit)

    @api.get("/settings")
    def settings():
        return {"live_trading_enabled": st.settings.live_trading_enabled,
                "live_trading_note": "read from the environment at start-up; cannot be changed through this API or by any agent",
                "data_dir": str(st.data_dir), "experiments_dir": str(st.exp_dir), "auth_required": not insecure_local,
                "credentials": {"anthropic": llm_mod.credentials_present(), "kite": st.settings.kite_credentials_present,
                                "whatsapp": st.notifier.channels["whatsapp"].configured, "telegram": st.notifier.channels["telegram"].configured,
                                "human_approval_secret_visible_to_api": bool(os.environ.get("HUMAN_APPROVAL_SECRET"))},
                "risk_limits_default": RiskLimits().to_dict(), "sandbox_limits": sandbox.SandboxLimits().__dict__,
                "compliance": [{"key": k, "text": v, "done": st.gate.compliance()[k]} for k, v in COMPLIANCE_ITEMS.items()]}

    # ------------------------------------------------------------------ data
    @api.get("/datasets")
    def datasets():
        out = []
        for d in list_datasets(st.data_dir):
            kinds: dict[str, int] = {}
            for i in d.instruments.values():
                kinds[i.kind.value] = kinds.get(i.kind.value, 0) + 1
            out.append({**{k: getattr(d.manifest, k) for k in ("dataset_id", "description", "source", "licence", "synthetic",
                                                               "created_at", "redistribution_allowed", "content_hash")},
                        "intervals": d.intervals(), "instruments": len(d.instruments), "kinds": kinds,
                        "raw_files": len(d.manifest.raw_files), "audit_entries": len(d.manifest.audit),
                        "range": {iv: d.date_range(iv) for iv in d.intervals()} if len(d.instruments) < 3000 else {}})
        return out

    @api.get("/datasets/{dataset_id}")
    def dataset(dataset_id: str):
        d = st.dataset(dataset_id)
        part = get_partition(reg, d).to_dict() if d.intervals() else None
        return {"manifest": {**d.manifest.to_dict(), "files": len(d.manifest.files)}, "partition": part,
                "corporate_actions": [c.to_dict() for c in d.corporate_actions()],
                "index_membership": [{"index": m.index, "symbol": m.symbol, "start": str(m.start), "end": str(m.end) if m.end else None}
                                     for m in d.index_membership()]}

    @api.get("/datasets/{dataset_id}/quality")
    def quality(dataset_id: str, interval: str = "1d", kind: str = "EQ"):
        d = st.dataset(dataset_id)
        syms = [s for s in d.symbols(interval) if kind == "ALL" or d.instruments[s].kind.value in kind.split(",")]
        return clean(dataset_quality(d, interval, symbols=syms, max_symbols=300))

    @api.get("/datasets/{dataset_id}/instruments")
    def instruments(dataset_id: str, kind: str | None = None, q: str = "", underlying: str | None = None, limit: int = 500):
        d = st.dataset(dataset_id)
        rows = [i.to_dict() for i in d.instruments.values()
                if (not kind or i.kind.value == kind) and q.upper() in i.symbol and (not underlying or i.underlying == underlying)]
        return {"total": len(rows), "items": sorted(rows, key=lambda r: r["symbol"])[:limit]}

    @api.get("/datasets/{dataset_id}/bars")
    def bars(dataset_id: str, symbol: str, interval: str = "1d", start: str | None = None, end: str | None = None, limit: int = 2000):
        d = st.dataset(dataset_id)
        if not d.has_bars(symbol, interval):
            raise HTTPException(404, f"no {interval} bars for {symbol}")
        df = d.bars(symbol, interval, start, end).tail(limit)
        return clean({"symbol": symbol, "interval": interval, "synthetic": d.synthetic, "instrument": d.instruments[symbol].to_dict(),
                      "ts": [str(t) for t in df["ts"]], **{c: df[c].tolist() for c in ("open", "high", "low", "close", "volume", "oi")}})

    @api.get("/datasets/{dataset_id}/chain")
    def chain(dataset_id: str, underlying: str, date: str | None = None):
        """Option chain as of one session, with implied volatility and Greeks computed from the stored premiums."""
        from nseql.analytics.greeks import bs_greeks, implied_vol, year_fraction
        d = st.dataset(dataset_id)
        und = d.bars(underlying, "1d", end=date).tail(1)
        if und.empty:
            raise HTTPException(404, "no underlying price on or before that date")
        day, spot = und["ts"].iloc[0], float(und["close"].iloc[0])
        rows = []
        for s, i in d.instruments.items():
            if i.underlying != underlying or not i.is_option or not i.listed_on(day.date()):
                continue
            b = d.bars(s, "1d", day.date(), day.date())
            if b.empty:
                continue
            px = float(b["close"].iloc[0])
            t = year_fraction((i.expiry - day.date()).days)
            iv = implied_vol(px, spot, i.strike, t, kind=i.option_type)
            g = bs_greeks(spot, i.strike, t, iv, kind=i.option_type) if iv == iv else None
            rows.append({"symbol": s, "expiry": str(i.expiry), "strike": i.strike, "type": i.option_type, "close": px,
                         "volume": int(b["volume"].iloc[0]), "oi": int(b["oi"].iloc[0]), "iv": iv,
                         "delta": g.delta if g else None, "gamma": g.gamma if g else None, "theta": g.theta if g else None,
                         "vega": g.vega if g else None})
        return clean({"underlying": underlying, "date": str(day.date()), "spot": spot, "synthetic": d.synthetic,
                      "greeks_note": "computed from stored premiums with Black-Scholes; not vendor data",
                      "expiries": sorted({r["expiry"] for r in rows}), "rows": sorted(rows, key=lambda r: (r["expiry"], r["strike"], r["type"]))})

    @api.get("/market/overview")
    def market_overview(dataset_id: str = FIXTURE_ID):
        from nseql.agents.team import MarketIntelligenceAgent
        d = st.dataset(dataset_id)
        part = get_partition(reg, d)
        brief = MarketIntelligenceAgent().brief(d, part.dev_start, part.dev_end)
        rows, rets = [], {}
        for s in d.symbols("1d"):
            i = d.instruments[s]
            if not (i.is_cash or i.kind.value == "INDEX"):
                continue
            b = d.bars(s, "1d", part.dev_start, part.val_end)
            if len(b) < 30:
                continue
            c = b["close"].to_numpy()
            for ca in d.corporate_actions():
                if ca.symbol == s and ca.kind in ("split", "bonus"):
                    c = np.where(b["ts"].dt.date.to_numpy() < ca.ex_date, c / ca.ratio, c)
            r = pd.Series(c, index=b["ts"]).pct_change()
            rets[s] = r
            rows.append({"symbol": s, "kind": i.kind.value, "sector": i.sector, "last": float(c[-1]), "ret_1m": float(c[-1] / c[-22] - 1),
                         "ret_3m": float(c[-1] / c[-64] - 1) if len(c) > 64 else None, "vol_20d": float(r.tail(20).std() * np.sqrt(252)),
                         "above_50d": bool(c[-1] > c[-50:].mean()), "traded_value": float((b["close"] * b["volume"]).tail(20).median()),
                         "listed_to": str(i.listed_to) if i.listed_to else None})
        eq = [r for r in rows if r["kind"] != "INDEX"]
        corr = pd.DataFrame({k: v for k, v in rets.items() if d.instruments[k].is_cash}).tail(120).dropna(axis=1, thresh=60).corr()
        return clean({"dataset_id": d.id, "synthetic": d.synthetic, "as_of": part.val_end,
                      "as_of_note": "statistics use development + validation data only; the sealed window is never shown here",
                      "brief": brief.model_dump(), "symbols": rows,
                      "breadth": {"above_50d": sum(r["above_50d"] for r in eq), "total": len(eq)},
                      "correlation": {"labels": list(corr.columns), "matrix": corr.round(3).fillna(0).to_numpy().tolist()}})

    @api.get("/market/structure")
    def market_structure():
        return structure.timeline()

    @api.get("/events")
    def events(as_of: str | None = None, symbol: str | None = None, category: str | None = None):
        return {"count": st.events.count(), "note": "no news content ships with the platform; ingest a licensed feed",
                "items": st.events.as_of(as_of or datetime.now(), symbol=symbol, category=category)}

    # ------------------------------------------------------------------ strategies & code
    @api.get("/strategies")
    def strategies():
        gen = []
        for h in reg.hypotheses(500):
            c = reg.code_for(h["id"])
            if c:
                gen.append({"hypothesis_id": h["id"], "code_id": c["code_id"], "sha256": c["sha256"], "family": h["family"],
                            "status": h["status"], "statement": h["statement"], "origin": h["origin"], "created_at": c["created_at"]})
        return {"library": [c.describe() for c in strategy_registry.STRATEGIES.values()], "generated": gen}

    @api.get("/code/{code_id}")
    def code(code_id: str):
        c = reg.code(code_id)
        if not c:
            raise HTTPException(404, "unknown code id")
        return {**c, "hypothesis": reg.hypothesis(c["hypothesis_id"]), "gate": st.gate.check(c["sha256"]).to_dict()}

    @api.get("/strategies/{name}/source")
    def library_source(name: str):
        import inspect
        try:
            cls = strategy_registry.get(name)
        except KeyError:
            raise HTTPException(404, "unknown strategy") from None
        return {"name": name, "source": inspect.getsource(cls), "describe": cls.describe(), "editable": False}

    class SourceIn(BaseModel):
        source: str = Field(max_length=sandbox.MAX_SOURCE_BYTES)
        dataset_id: str = FIXTURE_ID
        run: bool = False

    @api.post("/code/validate")
    def validate(body: SourceIn):
        """Static validation; with run=true also a sandboxed development-window smoke test + look-ahead trap."""
        rep = sandbox.validate_source(body.source)
        out = {"validation": rep.to_dict(), "run": None}
        if rep.ok and body.run:
            d = st.dataset(body.dataset_id)
            part = get_partition(reg, d)
            cfg = {"dataset_id": d.id, "start": part.dev_start, "end": part.dev_end, "strategies": [{"name": "editor", "params": {}}]}
            res = sandbox.run_jobs(body.source, [{"id": "bt", "config": cfg}, {"id": "la", "kind": "lookahead_audit", "config": cfg}], st.data_dir)
            bt = next((r for r in res["results"] if r["id"] == "bt"), None)
            la = next((r for r in res["results"] if r["id"] == "la"), None)
            out["run"] = {"ok": res["ok"], "error": res["error"] or (bt or {}).get("error"), "isolation": res["isolation"],
                          "window": [part.dev_start, part.dev_end], "metrics": (bt or {}).get("summary", {}).get("metrics") if bt else None,
                          "flags": (bt or {}).get("summary", {}).get("flags") if bt else None,
                          "lookahead": {k: la.get(k) for k in ("passed", "orders_checked", "first_difference", "error")} if la else None}
            reg.audit("user", "CODE_EDITOR_RUN", sha256=rep.sha256, ok=res["ok"])
        return clean(out)

    # ------------------------------------------------------------------ backtests & runs
    def _execute(cfg: BacktestConfig, kind: str = "backtest", partition: str = "user") -> dict:
        gen = [s for s in cfg.strategies if s.name.startswith("generated:")]
        if gen:
            if len(cfg.strategies) != 1:
                raise HTTPException(400, "a generated strategy can only be backtested on its own (it runs in the sandbox)")
            c = reg.code(gen[0].name.split(":", 1)[1])
            if not c:
                raise HTTPException(404, "unknown generated code id")
            ev = V.Evaluator(st.data_dir, "generated", source=c["source"], out_dir=st.exp_dir / "runs", capital=gen[0].capital,
                             base={k: v for k, v in cfg.model_dump().items() if k not in ("strategies", "symbols")})
            r = ev.run(params=gen[0].params, save=True)
            if not r.get("summary"):
                raise HTTPException(400, f"sandbox run failed: {r.get('error')}")
            reg.record_run(r["run_id"], r["summary"], kind=kind, partition=partition, path=r["path"], hypothesis_id=c["hypothesis_id"])
            return {"run_id": r["run_id"], "summary": r["summary"]}
        try:
            r = run_backtest(cfg, st.data_dir)
        except (KeyError, ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e)) from None
        path = r.save(st.exp_dir / "runs" / r.run_id)
        reg.record_run(r.run_id, r.summary, kind=kind, partition=partition, path=str(path))
        reg.audit("user", "BACKTEST_RUN", run_id=r.run_id, strategies=[s.name for s in cfg.strategies])
        return {"run_id": r.run_id, "summary": r.summary}

    @api.post("/backtests")
    def backtest(cfg: BacktestConfig):
        return clean(_execute(cfg))

    @api.get("/runs")
    def runs(limit: int = 200, kind: str | None = None, hypothesis_id: str | None = None):
        return clean(reg.runs(limit=limit, kind=kind, hypothesis_id=hypothesis_id))

    @api.get("/runs/{run_id}")
    def run_detail(run_id: str):
        r = reg.run(run_id)
        if not r:
            raise HTTPException(404, "unknown run")
        p = Path(r["path"]) if r.get("path") else None
        out = {"registry": r, "summary": None, "config": None, "artefacts": []}
        if p and p.exists():
            out["summary"] = json.loads((p / "summary.json").read_text())
            out["config"] = json.loads((p / "config.json").read_text())
            out["artefacts"] = sorted(f.name for f in p.iterdir())
        return clean(out)

    @api.get("/runs/{run_id}/equity")
    def run_equity(run_id: str, max_points: int = 1500):
        df = pd.read_parquet(run_dir(run_id) / "equity.parquet")
        if len(df) > max_points:
            df = df.iloc[np.unique(np.linspace(0, len(df) - 1, max_points).astype(int))]
        peak = df["equity"].cummax()
        return clean({"ts": [str(t) for t in df["ts"]], "equity": df["equity"].tolist(), "cash": df["cash"].tolist(),
                      "gross_exposure": df["gross_exposure"].tolist(), "margin_used": df["margin_used"].tolist(),
                      "drawdown": (df["equity"] / peak - 1).tolist(),
                      "books": {c[5:]: df[c].tolist() for c in df.columns if c.startswith("book:")}})

    @api.get("/runs/{run_id}/{what}")
    def run_table(run_id: str, what: str, limit: int = 5000, offset: int = 0):
        d = run_dir(run_id)
        if what in ("fills", "trades", "orders"):
            rows = json.loads((d / f"{what}.json").read_text())
        elif what == "ledger":
            rows = pd.read_parquet(d / "ledger.parquet").to_dict("records")
        elif what == "events":
            rows = [json.loads(l) for l in (d / "events.jsonl").read_text().splitlines() if l]
        else:
            raise HTTPException(404, "unknown table")
        return clean({"total": len(rows), "items": rows[offset:offset + limit]})

    @api.get("/replay/{run_id}/{trade_index}")
    def replay(run_id: str, trade_index: int, pad: int = 15):
        """Everything needed to replay one trade: bars around it, the orders and fills that made it,
        engine events for the symbol, and the cash-ledger entries it produced."""
        d = run_dir(run_id)
        trades = json.loads((d / "trades.json").read_text())
        if not 0 <= trade_index < len(trades):
            raise HTTPException(404, "trade index out of range")
        t = trades[trade_index]
        summary = json.loads((d / "summary.json").read_text())
        ds = st.dataset(summary["dataset"]["id"])
        iv = summary["period"]["interval"]
        b = ds.bars(t["symbol"], iv)
        i0 = int(b["ts"].searchsorted(pd.Timestamp(t["entry_ts"]))) - pad
        i1 = int(b["ts"].searchsorted(pd.Timestamp(t["exit_ts"]))) + pad
        w = b.iloc[max(i0, 0):i1 + 1]
        fills = [f for f in json.loads((d / "fills.json").read_text()) if f["symbol"] == t["symbol"] and f["book"] == t["book"]
                 and t["entry_ts"] <= f["ts"] <= t["exit_ts"]]
        oids = {f["order_id"] for f in fills}
        orders = [o for o in json.loads((d / "orders.json").read_text()) if o["id"] in oids]
        events = [json.loads(l) for l in (d / "events.jsonl").read_text().splitlines()
                  if f'"{t["symbol"]}"' in l and t["entry_ts"][:10] <= json.loads(l)["ts"][:10] <= t["exit_ts"][:10]][:300]
        led = pd.read_parquet(d / "ledger.parquet")
        fid = {f["id"] for f in fills}
        ledger = led[led["ref"].isin(fid)].to_dict("records")
        return clean({"trade": t, "index": trade_index, "total_trades": len(trades), "synthetic": ds.synthetic,
                      "bars": {"ts": [str(x) for x in w["ts"]], **{c: w[c].tolist() for c in ("open", "high", "low", "close", "volume")}},
                      "fills": fills, "orders": orders, "events": events, "ledger": ledger,
                      "signal_note": "an order is created at the close of the bar BEFORE its first fill; fills use the next bar"})

    class CompareIn(BaseModel):
        run_ids: list[str] = Field(min_length=1, max_length=12)

    @api.post("/compare")
    def compare(body: CompareIn):
        rows, curves, rets, warn = [], {}, {}, []
        for rid in body.run_ids:
            r = reg.run(rid)
            if not r:
                raise HTTPException(404, f"unknown run {rid}")
            rows.append({"run_id": rid, "strategy": r["strategy"], "params": r["params"], "partition": r["partition"],
                         "dataset_hash": r["dataset_hash"], "period": [r["period_start"], r["period_end"]], "metrics": r["metrics"],
                         "flags": r["flags"]})
            if r.get("path") and Path(r["path"]).exists():
                df = pd.read_parquet(Path(r["path"]) / "equity.parquet")
                s = df.groupby(df["ts"].dt.normalize())["equity"].last()
                curves[rid] = {"ts": [str(x.date()) for x in s.index], "value": (s / s.iloc[0]).tolist()}
                rets[rid] = s.pct_change()
        if len({(x["dataset_hash"], *x["period"]) for x in rows}) > 1:
            warn.append("runs use different datasets or periods — metrics are not directly comparable")
        ex = [json.loads((Path(reg.run(i)["path"]) / "summary.json").read_text())["execution"] for i in body.run_ids
              if reg.run(i).get("path") and Path(reg.run(i)["path"]).exists()]
        cf = [json.loads((Path(reg.run(i)["path"]) / "config.json").read_text()) for i in body.run_ids
              if reg.run(i).get("path") and Path(reg.run(i)["path"]).exists()]
        keys = ("cost_multiplier", "brokerage", "margin", "risk", "interval")
        if len({json.dumps(e, sort_keys=True) for e in ex}) > 1 or len({json.dumps({k: c.get(k) for k in keys}, sort_keys=True) for c in cf}) > 1:
            warn.append("runs use different execution / cost assumptions")
        corr = pf.correlation_report(pd.DataFrame(rets).dropna()) if len(rets) > 1 else None
        return clean({"rows": rows, "curves": curves, "correlation": corr, "warnings": warn,
                      "ranking_note": "rank on risk-adjusted, cost-inclusive, out-of-sample evidence — never on total profit alone"})

    class WalkForwardIn(BaseModel):
        strategy: str
        grid: dict[str, list] = Field(default_factory=dict)
        dataset_id: str = FIXTURE_ID
        train_days: int = Field(250, ge=60, le=2000)
        test_days: int = Field(60, ge=10, le=500)
        mode: str = "rolling"
        max_points: int = Field(12, ge=1, le=40)

    @api.post("/walkforward")
    def walkforward(body: WalkForwardIn):
        d = st.dataset(body.dataset_id)
        part = get_partition(reg, d)
        if body.strategy.startswith("generated:"):
            c = reg.code(body.strategy.split(":", 1)[1])
            if not c:
                raise HTTPException(404, "unknown generated code id")
            src, name, grid = c["source"], "generated", body.grid or (reg.hypothesis(c["hypothesis_id"])["spec"] or {}).get("param_grid", {})
        else:
            try:
                cls = strategy_registry.get(body.strategy)
            except KeyError as e:
                raise HTTPException(404, str(e)) from None
            src, name, grid = None, body.strategy, body.grid or cls.param_grid

        def work(job):
            ev = V.Evaluator(st.data_dir, name, source=src, base={"dataset_id": d.id}, out_dir=st.exp_dir / "runs")
            wf = V.walk_forward(ev, grid, start=part.dev_start, end=part.val_end, train_days=body.train_days, test_days=body.test_days,
                                mode=body.mode, max_points=body.max_points, dataset=d)
            wf.update(strategy=body.strategy, dataset_id=d.id, dataset_hash=d.content_hash, synthetic=d.synthetic,
                      window=[part.dev_start, part.val_end],
                      window_note="walk-forward uses development + validation data only; the sealed window is excluded")
            for f in wf.get("folds", []):
                if f.get("run_id"):
                    rr = ev.out_dir / f["run_id"] / "summary.json"
                    if rr.exists():
                        reg.record_run(f["run_id"], json.loads(rr.read_text()), kind="walkforward", partition="dev+validation", path=str(rr.parent))
            wid = reg.add_artifact("WalkForwardReport", "user", clean(wf))
            reg.audit("user", "WALK_FORWARD", strategy=body.strategy, artifact=wid, backtests=wf.get("backtests_run"))
            return {"artifact_id": wid, **clean(wf)}
        return st.job("walkforward", work, strategy=body.strategy)

    @api.get("/walkforward")
    def walkforward_reports():
        return clean([{"id": a["id"], "created_at": a["created_at"], **a["payload"]} for a in reg.artifacts(typ="WalkForwardReport")][::-1])

    class PortfolioIn(BaseModel):
        strategies: list[StrategyRef] = Field(min_length=1, max_length=8)
        method: str = "equal"
        capital: float = Field(3_000_000, gt=0)
        dataset_id: str = FIXTURE_ID
        target_vol: float = 0.10

    @api.post("/portfolio/simulate")
    def portfolio(body: PortfolioIn):
        """Weights are estimated on the development window, then every strategy trades the validation
        window together on ONE shared account and event stream."""
        if body.method not in pf.METHODS:
            raise HTTPException(400, f"method must be one of {pf.METHODS}")
        if any(s.name.startswith("generated:") for s in body.strategies):
            raise HTTPException(400, "portfolio simulation supports library strategies only (generated code runs sandboxed, one at a time)")
        d = st.dataset(body.dataset_id)
        part = get_partition(reg, d)
        rets, labels = {}, []
        for i, s in enumerate(body.strategies):
            lab = f"{s.name}#{i + 1}"
            labels.append(lab)
            r = run_backtest(BacktestConfig(dataset_id=d.id, start=part.dev_start, end=part.dev_end,
                                            strategies=[StrategyRef(name=s.name, params=s.params, capital=1_000_000)]), st.data_dir)
            e = r.equity_frame()
            rets[lab] = e.groupby(e["ts"].dt.normalize())["equity"].last().pct_change()
        R = pd.DataFrame(rets).dropna()
        w = pf.weights(R, body.method, target_vol=body.target_vol)
        refs = [StrategyRef(name=s.name, params=s.params, capital=max(round(body.capital * w[l], 2), 1.0), book=l)
                for s, l in zip(body.strategies, labels)]
        res = run_backtest(BacktestConfig(dataset_id=d.id, start=part.dev_start, end=part.val_end, strategies=refs,
                                          label=f"portfolio:{body.method}"), st.data_dir)
        path = res.save(st.exp_dir / "runs" / res.run_id)
        reg.record_run(res.run_id, res.summary, kind="portfolio", partition="dev+validation", path=str(path))
        acct = res.engine.account
        e = res.equity_frame()
        books = pd.DataFrame({b: e.groupby(e["ts"].dt.normalize())[f"book:{b}"].last().pct_change() for b in labels}).dropna()
        val = books[books.index >= pd.Timestamp(part.val_start)]
        pos = {b.id: {p.symbol: p.qty * acct.marks.get(p.symbol, 0) / 100 for p in b.positions.values()} for b in acct.books.values()}
        flat = [{"symbol": p.symbol, "qty": p.qty, "asof": str(e["ts"].iloc[-1])} for b in acct.books.values() for p in b.positions.values()]
        tot = e.groupby(e["ts"].dt.normalize())["equity"].last()
        vt = tot[tot.index >= pd.Timestamp(part.val_start)].pct_change().dropna()
        return clean({
            "run_id": res.run_id, "method": body.method, "weights": w, "cash_weight": 1 - sum(w.values()),
            "weights_estimated_on": [part.dev_start, part.dev_end], "evaluated_on": [part.val_start, part.val_end],
            "synthetic": d.synthetic, "metrics_full_run": res.metrics, "per_book": res.summary["per_book"],
            "validation_window": {"sharpe": V.sharpe(vt.to_numpy()), "total_return": float((1 + vt).prod() - 1),
                                  "max_drawdown": V.drawdown_stats((1 + vt).cumprod())["max_drawdown"] if len(vt) else None},
            "correlation_dev": pf.correlation_report(R), "correlation_validation": pf.correlation_report(val),
            "overlap": pf.overlap_report(pos),
            "exposure": pf.exposure_report(flat, acct.instruments, {k: v / 100 for k, v in acct.marks.items()}),
            "capital_check": {"sum_of_book_cash": sum(b.cash for b in acct.books.values()) / 100, "account_cash": acct.cash / 100,
                              "reconciliation_ok": res.summary["reconciliation"]["ok"],
                              "margin_used_peak": float(e["margin_used"].max()), "gross_exposure_peak": float(e["gross_exposure"].max())},
            "rejected_for_capital": sum(1 for o in res.engine.orders if o.reason.startswith("INSUFFICIENT_MARGIN")),
        })

    # ------------------------------------------------------------------ research
    class ResearchIn(BaseModel):
        dataset_id: str = FIXTURE_ID
        max_iterations: int = Field(3, ge=1, le=12)
        max_backtests: int = Field(300, ge=10, le=3000)
        max_wall_seconds: float = Field(900, ge=30, le=7200)
        max_sealed_evaluations: int = Field(1, ge=0, le=5)
        walk_forward: bool = True
        seed: int = 0
        use_llm: bool = True

    @api.post("/research/run")
    def research_run(body: ResearchIn):
        st.dataset(body.dataset_id)
        ok, detail = sandbox.isolation_status()
        if not ok:
            raise HTTPException(409, "Research runs AI-written strategy code, which only runs inside the Linux sandbox, and that "
                                     f"is not available on this machine ({detail}). Backtests, screening, paper trading and the "
                                     "Command Deck all still work. To enable research on Windows, run the lab in Docker Desktop.")
        if any(j["kind"] == "research" and j["status"] == "running" for j in st.jobs.values()):
            raise HTTPException(409, "a research run is already in progress")

        def work(job):
            loop = ResearchLoop(st.data_dir, st.exp_dir, reg, dataset_id=body.dataset_id, seed=body.seed,
                                llm=llm_mod.default_client() if body.use_llm else None, notify=st.notify,
                                live_enabled=st.settings.live_trading_enabled, memory=st.brain.memory,
                                budget=ResearchBudget(body.max_iterations, body.max_backtests, body.max_wall_seconds,
                                                      body.max_sealed_evaluations, walk_forward=body.walk_forward))
            loop.progress = lambda m: job["progress"].append({**m, "t": round(time.time() - st.started)}) or job["progress"].__delitem__(slice(0, -60))
            job["meta"]["experiment_id"] = None
            out = loop.run()
            job["meta"]["experiment_id"] = out["experiment_id"]
            return out
        return st.job("research", work, budget=body.model_dump())

    @api.get("/jobs")
    def jobs():
        return clean([{k: v for k, v in j.items() if k != "result"} | {"has_result": j["result"] is not None}
                      for j in sorted(st.jobs.values(), key=lambda j: j["started"], reverse=True)][:50])

    @api.get("/jobs/{job_id}")
    def job(job_id: str):
        if job_id not in st.jobs:
            raise HTTPException(404, "unknown job")
        return clean(st.jobs[job_id])

    @api.get("/research/agents")
    def agents():
        msgs = reg.messages(limit=3000)
        role = {"research_director": "Plans experiments, allocates the compute budget, decides promote / reject, alone may open the sealed set",
                "market_intelligence": "Describes the development sample: volatility, correlation, momentum / reversal tendencies, liquidity",
                "strategy_inventor": "Proposes falsifiable hypotheses as declarative specs (LLM if configured, else a hypothesis grammar)",
                "strategy_developer": "Turns a spec into a Python strategy module and statically validates it",
                "backtest_controller": "Runs sandboxed development / validation tests and captures every result",
                "quant_auditor": "Independent critic: look-ahead trap, overfitting, cost fragility, multiple-testing, baselines",
                "risk_portfolio": "Drawdown, leverage, tail risk, redundancy against existing candidates",
                "learning": "Diagnoses failures, chooses the next research direction, never sees sealed results",
                "execution_readiness": "Checks a candidate against broker capability and compliance preconditions"}
        out = []
        for a in AGENTS:
            mine = [m for m in msgs if m["sender"] == a]
            out.append({"name": a, "role": role[a], "messages_sent": len(mine), "last_active": mine[-1]["created_at"] if mine else None,
                        "last_task": mine[-1]["task_type"] if mine else None,
                        "implementation": ("LLM (" + llm_mod.MODEL + ") with grammar fallback" if llm_mod.credentials_present() else "hypothesis grammar (no LLM configured)")
                        if a == "strategy_inventor" else "deterministic"})
        return {"agents": out, "recent_messages": msgs[-150:][::-1],
                "boundaries": ["agents exchange typed artefacts only", "generated code runs only in the sandbox",
                               "no agent can import the execution service, read credentials, or alter LIVE_TRADING_ENABLED",
                               "only the research director can open the sealed set, once per hypothesis"]}

    @api.get("/research/experiments")
    def experiments():
        return clean(reg.experiments(100))

    @api.get("/research/experiments/{eid}")
    def experiment(eid: str):
        e = reg.experiment(eid)
        if not e:
            raise HTTPException(404, "unknown experiment")
        return clean({"experiment": e, "messages": reg.messages(eid), "artifacts": reg.artifacts(experiment_id=eid),
                      "runs": reg.runs(limit=2000, experiment_id=eid)})

    @api.get("/research/hypotheses")
    def hypotheses(status: str | None = None):
        return clean(reg.hypotheses(500, status))

    @api.get("/research/hypotheses/{hid}")
    def hypothesis(hid: str):
        h = reg.hypothesis(hid)
        if not h:
            raise HTTPException(404, "unknown hypothesis")
        return clean({"hypothesis": h, "code": reg.code_for(hid), "artifacts": reg.artifacts(hypothesis_id=hid),
                      "runs": reg.runs(limit=500, hypothesis_id=hid), "lessons": [l for l in reg.lessons(500) if l["hypothesis_id"] == hid],
                      "children": [x["id"] for x in reg.hypotheses(1000) if x["parent_id"] == hid]})

    @api.get("/research/memory")
    def memory():
        runs_ = reg.runs(limit=100000)
        fam: dict[str, dict] = {}
        for h in reg.hypotheses(100000):
            f = fam.setdefault(h["family"], {"tested": 0, "rejected": 0, "survived": 0})
            f["tested"] += 1
            f["survived" if h["status"] in ("paper_candidate", "advance_to_sealed") else "rejected"] += h["status"] != "proposed"
        return clean({"lessons": reg.lessons(300), "families": fam, "sealed_evaluations": reg.sealed_evaluations(),
                      "trial_count": reg.trial_count(), "runs_by_partition": pd.Series([r["partition"] for r in runs_]).value_counts().to_dict() if runs_ else {}})

    class ChatIn(BaseModel):
        question: str = Field(min_length=1, max_length=4000)
        run_id: str | None = None

    @api.post("/chat")
    def chat(body: ChatIn):
        return analyst.answer(reg, body.question, body.run_id)

    # ------------------------------------------------------------------ paper trading
    class PaperIn(BaseModel):
        strategy: str | None = None           # library name, or None for a manual-only session
        params: dict = Field(default_factory=dict)
        capital: float = Field(1_000_000, gt=0)
        manual_capital: float = Field(500_000, gt=0)
        dataset_id: str = FIXTURE_ID
        window: str = "sealed"                # replay feed: sealed | validation | all
        label: str = ""
        feed: str = "replay"                  # replay | kite_daily
        symbols: list[str] = Field(default_factory=list, max_length=250)   # kite_daily only
        auto_bars: int = Field(0, ge=0, le=50)   # replay only: bars the scheduler advances per tick

    def _kite_api():
        from nseql.data.adapters.kite import KiteHistorical, load_session
        ses = load_session(st.exp_dir) or {}
        return KiteHistorical(os.environ.get("KITE_API_KEY") or ses.get("api_key"), os.environ.get("KITE_ACCESS_TOKEN") or ses.get("access_token"))

    _angel: dict = {}

    def _angel_api():
        """The live poller's client. It fails fast (2026-11-27: Angel One answered HTTP 403 'exceeding access rate'; the
        default 4 retries with 1-8 s waits made one polling round take 56 s and 163 minutes became catch-up). A refused
        stock is fetched again next minute instead; requests are spaced a little wider than the documented limit."""
        from nseql.data.adapters.angelone import AngelHistorical
        if "api" not in _angel:
            _angel["api"] = AngelHistorical(session_dir=st.exp_dir, min_interval_s=0.45, max_retries=1, max_backoff_s=2.0)
        return _angel["api"]

    def _calendar():
        from nseql.instruments.calendar import TradingCalendar
        hol = st.exp_dir / "holidays.json"
        return TradingCalendar.from_file(hol) if hol.exists() else TradingCalendar()

    def _build_session(sid: str, meta: dict) -> tuple[PaperSession, int]:
        """Construct a session from its stored configuration. Used for new sessions and for restoring
        after a restart, so both go through exactly the same code. Returns (session, warm-up steps to
        run for a brand-new replay session)."""
        allocs = [Allocation(ManualBook(), "manual", meta["manual_capital"])]
        strat = None
        if meta.get("strategy"):
            strat = strategy_registry.create(meta["strategy"], meta.get("params") or {})
            allocs.insert(0, Allocation(strat, "algo", meta["capital"]))
        warm = 0
        if meta["feed"] in ("kite_daily", "angel_daily"):
            feed = KiteDailyFeed(meta["kite"], meta["live_from"], api_factory=_kite_api if meta["feed"] == "kite_daily" else _angel_api,
                                 calendar=_calendar())
            feed.kind = meta["feed"]
        else:
            from nseql.backtester.runner import default_symbols
            d = st.dataset(meta["dataset_id"])
            part = get_partition(reg, d)
            syms = default_symbols(d, [strat] if strat else [strategy_registry.create("buy_and_hold")], "1d")
            start = {"sealed": part.dev_start, "validation": part.dev_start, "all": None}[meta["window"]]
            end = {"sealed": part.sealed_end, "validation": part.val_end, "all": None}[meta["window"]]
            feed = ReplayFeed(d, syms, "1d", start, end)
            cut = {"sealed": part.sealed_start, "validation": part.val_start}.get(meta["window"])
            if cut:
                warm = int((feed._portal.timeline < pd.Timestamp(cut).value).sum())
        ps = PaperSession(feed, allocs, kill=st.kill, notify=st.notify, label=meta.get("label") or meta.get("strategy") or "manual",
                          journal=lambda rec, _sid=sid: st.store.append(_sid, rec))
        return ps, warm

    def _restore_sessions() -> None:
        """Rebuild every open session by replaying its journal. Exact, because the engine is deterministic."""
        for sid in st.store.sessions():
            try:
                meta = st.store.meta(sid)
                ps, _ = _build_session(sid, meta)
                recs = st.store.records(sid)
                ps.replaying = True
                for rec in recs:
                    ps.apply_record(rec)
                ps.replaying = False
                bars = [r for r in recs if r["t"] == "bar"]
                if meta["feed"] == "replay":
                    ps.feed.skip(len(bars))
                elif bars:
                    ps.feed.last_date = pd.Timestamp(bars[-1]["ts"]).date()
                st.sessions[sid], st.session_meta[sid] = ps, meta
            except Exception as e:      # a session that cannot be restored is reported, never silently dropped
                st.restore_errors[sid] = f"{type(e).__name__}: {e}"
                reg.audit("system", "PAPER_SESSION_RESTORE_FAILED", session=sid, error=st.restore_errors[sid])
        if st.sessions or st.restore_errors:
            reg.audit("system", "PAPER_SESSIONS_RESTORED", restored=sorted(st.sessions), failed=sorted(st.restore_errors))

    @api.post("/paper/sessions")
    def paper_start(body: PaperIn):
        if body.strategy and body.strategy.startswith("generated:"):
            raise HTTPException(400, "paper trading of generated code is NOT IMPLEMENTED: it would have to run inside the sandbox "
                                     "process per bar. Promote it by adding a reviewed copy to the strategy library.")
        if body.feed not in ("replay", "kite_daily", "angel_daily"):
            raise HTTPException(400, "feed must be 'replay', 'kite_daily' or 'angel_daily'")
        sid = f"paper_{uuid.uuid4().hex[:8]}"
        meta = {**body.model_dump(), "session_id": sid, "created": datetime.now().isoformat(timespec="seconds"), "closed": False}
        try:
            if body.strategy:
                cls = strategy_registry.get(body.strategy)
                cls(**body.params)
                if body.feed != "replay" and (cls.requires != "EQ" or "1d" not in cls.intervals):
                    raise ValueError(f"the {body.feed} feed supports daily cash-equity strategies only")
            if body.feed in ("kite_daily", "angel_daily"):
                if not body.symbols:
                    raise ValueError(f"{body.feed} needs a list of NSE symbols")
                if body.feed == "kite_daily":
                    from nseql.data.adapters.kite_import import resolve
                    nse = _kite_api().instruments("NSE")
                    found, missing = resolve(nse, nse[nse["segment"] == "INDICES"], [*body.symbols, "NIFTY 50"])
                else:
                    from nseql.data.adapters.angelone import resolve as angel_resolve
                    found, missing = angel_resolve(_angel_api().instruments(st.exp_dir), [*body.symbols, "NIFTY 50"])
                if missing:
                    raise ValueError(f"not found in Kite's NSE instrument list: {missing}")
                meta["kite"] = found
                meta["live_from"] = datetime.now().date().isoformat()
            else:
                st.dataset(body.dataset_id)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(400, f"{type(e).__name__}: {e}") from None
        st.store.create(sid, meta)
        ps, warm = _build_session(sid, meta)
        with st.lock:
            if warm:       # fast-forward through history so indicators are warm; trading in the warm-up is part of the record
                ps.advance(warm)
            st.sessions[sid], st.session_meta[sid] = ps, meta
        reg.audit("user", "PAPER_SESSION_STARTED", session=sid, strategy=body.strategy, feed=body.feed, window=body.window)
        if body.feed in ("kite_daily", "angel_daily"):
            scheduler.tick()      # load the warm-up history now rather than at the next timer tick
        return {"session_id": sid, "persisted": True, **clean(ps.state())}

    def _paper_provenance(ps) -> dict:
        from nseql.screening.provenance import classify
        syn = getattr(getattr(ps.feed, "ds", None), "synthetic", None)
        return classify(ps.feed, synthetic=syn, experiments_dir=st.exp_dir)

    def _session(sid: str) -> PaperSession:
        if sid not in st.sessions:
            raise HTTPException(404, "unknown paper session" + (f" (it could not be restored: {st.restore_errors[sid]})" if sid in st.restore_errors else ""))
        return st.sessions[sid]

    @api.get("/paper/sessions")
    def paper_list():
        return clean([{"session_id": k, **{x: v for x, v in s.state().items() if x in ("label", "created", "now", "steps", "remaining",
                                                                                       "halted", "equity", "capital", "feed", "feed_note")}}
                      for k, s in st.sessions.items()])

    @api.get("/paper/sessions/{sid}")
    def paper_state(sid: str):
        s_ = _session(sid)
        return {"session_id": sid, "persisted": True, "config": {k: v for k, v in st.session_meta[sid].items() if k != "kite"},
                "feed_status": getattr(s_.feed, "status", None), "feed_gaps": getattr(s_.feed, "gaps", [])[-20:],
                "data_source": _paper_provenance(s_), **clean(s_.state())}

    @api.post("/paper/sessions/{sid}/close")
    def paper_close(sid: str):
        """Stop tracking a session. Its journal is kept on disk; it is no longer restored or scheduled."""
        _session(sid)
        with st.lock:
            st.store.close(sid)
            st.sessions.pop(sid, None)
            st.session_meta.pop(sid, None)
        reg.audit("user", "PAPER_SESSION_CLOSED", session=sid)
        return {"closed": sid}

    @api.get("/paper/scheduler")
    def scheduler_status():
        return clean({**scheduler.status(), "restore_errors": st.restore_errors, "sessions": len(st.sessions),
                      "holiday_calendar": "supplied" if (st.exp_dir / "holidays.json").exists() else "NOT SUPPLIED (weekends only)"})

    @api.post("/paper/scheduler/tick")
    def scheduler_tick():
        """Run one scheduler pass now (the timer does this every minute when the scheduler is enabled)."""
        return clean({"done": scheduler.tick(), **scheduler.status()})

    class AdvanceIn(BaseModel):
        steps: int = Field(1, ge=1, le=500)

    @api.post("/paper/sessions/{sid}/advance")
    def paper_advance(sid: str, body: AdvanceIn):
        s = _session(sid)
        with st.lock:
            done = s.advance(body.steps)
        return {"session_id": sid, "advanced": done, **clean(s.state())}

    class PaperOrderIn(BaseModel):
        symbol: str
        qty: int
        type: str = "MARKET"
        limit: float | None = None
        stop: float | None = None
        tif: str = "DAY"

    @api.post("/paper/sessions/{sid}/orders")
    def paper_order(sid: str, body: PaperOrderIn):
        s = _session(sid)
        if body.qty == 0 or body.symbol not in s.portal.instruments:
            raise HTTPException(400, "unknown symbol or zero quantity")
        out = s.submit_manual(body.model_dump())
        reg.audit("user", "PAPER_ORDER", session=sid, **body.model_dump(), result=out["status"])
        return out

    # ------------------------------------------------------------------ learning brain
    brain = st.brain

    @api.get("/brain/summary")
    def brain_summary():
        return clean(brain.summary())

    @api.get("/brain/reports/{run_id}")
    def brain_report(run_id: str, curves: bool = True):
        try:
            r = brain.report(run_id)
        except KeyError:
            raise HTTPException(404, "unknown report") from None
        if not curves:
            for a in r["arms"].values():
                a.pop("curve", None)
        return clean(r)

    @api.get("/brain/verify")
    def brain_verify():
        return {"memory": brain.memory.verify(), "probes": brain.probes()}

    class BrainBenchIn(BaseModel):
        dataset_id: str = FIXTURE_ID
        negative_control: bool = False      # also run the zero-drift random-walk control
        label: str = ""

    @api.post("/brain/benchmark")
    def brain_benchmark(body: BrainBenchIn):
        d = st.dataset(body.dataset_id)
        part = get_partition(reg, d)
        if any(j["kind"] == "brain_benchmark" and j["status"] == "running" for j in st.jobs.values()):
            raise HTTPException(409, "a learning benchmark is already running")

        def work(job):
            out = {"main": brain.run_benchmark(d.id, end_date=part.val_end, label=body.label or f"{d.id} development+validation",
                                               progress=lambda i, n: job["progress"].append({"epoch": i, "of": n}))["run_id"]}
            if body.negative_control:
                from nseql.data.fixtures import generate_null_fixture
                if not (st.data_dir / "null_v1").exists():
                    generate_null_fixture(st.data_dir)
                out["negative_control"] = brain.run_benchmark("null_v1", end_date=part.val_end, label="negative control (random walk)")["run_id"]
            reg.audit("user", "BRAIN_BENCHMARK", **out)
            return out
        return st.job("brain_benchmark", work, dataset=d.id)

    # ------------------------------------------------------------------ one-minute screening (nseql.screening)
    screening: dict = {"sch": None, "runs": {}}

    def _run_id(meta: dict) -> str:
        return f"{meta.get('mode', 'replay')}:{Path(meta['root']).name}"

    def _live_active() -> bool:
        return (screening.get("live") or {}).get("state") in ("starting", "running")

    def _register(sch, meta: dict, activate: bool) -> str:
        """Every run has an explicit identity (review 2026-11-24, finding 3). The dashboard's active run is the
        live paper account while it starts or runs; a finished replay is registered beside it, never over it."""
        rid = _run_id(meta)
        screening["runs"][rid] = (sch, meta)
        if activate:
            screening["sch"], screening["meta"] = sch, meta
        return rid

    def _screening_open():
        """Reopen the most recent screening run after an API restart (its checkpoint is recovered)."""
        if screening["sch"] is not None:
            return screening["sch"]
        if (screening.get("live") or {}).get("state") in ("starting", "running"):
            return None                             # the live bot owns the account; a read-only copy would replace it on the dashboard
        meta = st.exp_dir / "screening" / "current.json"
        if not meta.exists():
            return None
        from nseql.screening.scheduler import MinuteScheduler
        m = json.loads(meta.read_text())
        from nseql.screening.scheduler import ReplayMinuteFeed
        feed = ReplayMinuteFeed({}, f"replay of {m.get('dataset')} (finished)", synthetic=bool(m.get("synthetic"))) if m["mode"] == "replay" else None
        from nseql.screening.execution import PortfolioRules
        try:                                        # a live account keeps its own starting capital
            screening["sch"] = MinuteScheduler(Path(m["root"]), m["symbols"], m["configs"], kill=st.kill, mode=m["mode"], feed=feed,
                                               experiments_dir=st.exp_dir,
                                               portfolio=(PortfolioRules.live(m.get("start_cash") or m["capital"]) if m.get("rules_version") else PortfolioRules(capital=m["capital"]))
                                               if m.get("capital") else True)
        except ValueError as e:                     # saved with another strategy list: report it, do not break every endpoint
            if "registry" not in str(e):
                raise
            screening["outdated"] = (f"The last screening run ({Path(m['root']).name}) was made with an older strategy list and cannot be "
                                     "resumed. Start a new replay, or restart with live screening for a fresh paper account.")
            return None
        screening["meta"] = m
        _register(screening["sch"], m, activate=True)
        return screening["sch"]

    class ScreenReplayIn(BaseModel):
        dataset_id: str = FIXTURE_ID
        sessions: int = Field(5, ge=1, le=60)
        configs: int | None = Field(None, ge=1, le=50_000)

    @api.post("/screening/replay")
    def screening_replay(body: ScreenReplayIn):
        """Run the one-minute scheduler over stored 1-minute bars (a REPLAY, not a live feed)."""
        from nseql.screening.scheduler import MinuteScheduler, ReplayMinuteFeed
        d = st.dataset(body.dataset_id)
        syms = d.symbols("1m")
        if not syms:
            raise HTTPException(400, f"dataset {d.id} has no 1-minute bars")
        if any(j["kind"] == "screening_replay" and j["status"] == "running" for j in st.jobs.values()):
            raise HTTPException(409, "a screening replay is already running")
        frames = {}
        for s in syms:
            df = d.bars(s, "1m")
            days = sorted(df["ts"].dt.normalize().unique())[: body.sessions]
            frames[s] = df[df["ts"].dt.normalize().isin(days)].reset_index(drop=True)
        root = st.exp_dir / "screening" / f"replay_{datetime.now():%Y%m%d_%H%M%S}"

        def work(job):
            feed = ReplayMinuteFeed(frames, f"replay of {d.id}" + (" (SYNTHETIC)" if d.synthetic else ""), synthetic=d.synthetic)
            sch = MinuteScheduler(root, syms, body.configs, feed=feed, kill=st.kill, mode="replay", experiments_dir=st.exp_dir)
            mins = feed.minutes()
            for k, m in enumerate(mins):
                sch.run_cycle(m + pd.Timedelta(seconds=6))
                if k % 50 == 0 or k == len(mins) - 1:
                    job["progress"].append({"minute": k + 1, "of": len(mins)})
            sch.checkpoint()
            meta = {"root": str(root), "symbols": syms, "configs": body.configs, "mode": "replay", "dataset": d.id, "synthetic": d.synthetic}
            activate = not _live_active()
            if activate:                                      # never point a restart at a replay while a live account runs
                (st.exp_dir / "screening" / "current.json").write_text(json.dumps(meta))
            _register(sch, meta, activate)
            reg.audit("user", "SCREENING_REPLAY", dataset=d.id, registered=len(sch.reg), minutes=len(mins))
            return {"registered": len(sch.reg), "minutes": len(mins), **sch.store.counts()}
        return st.job("screening_replay", work, dataset=d.id)

    def _watchlist() -> list[str]:
        from nseql.data.adapters.angelone import watchlist
        return watchlist(st.exp_dir)

    def _attach_challenger(sch, name: str, syms: list[str], log) -> None:
        """Forward contest: an isolated challenger paper account fed the incumbent's exact bars every minute."""
        from nseql.screening.challenger import CHALLENGER_VERSION, challenger_rules, factory
        from nseql.screening.scheduler import MinuteScheduler
        from nseql.screening.execution import EXECUTION_VERSION
        # one forward contest per challenger version AND execution version: a changed execution model starts a new contest
        # (new folder, manifest frozen at inception); the earlier challenger account is kept unchanged for audit
        croot = st.exp_dir / "screening" / f"{name}_challenger_{CHALLENGER_VERSION.replace('.', '_')}_x{EXECUTION_VERSION.replace('.', '')}"
        cf = croot / "live.json"
        now = datetime.now()
        if cf.exists():
            cm = json.loads(cf.read_text())
        else:
            first_day = now.date() if now.hour * 60 + now.minute < 9 * 60 + 16 else None
            cm = {"challenger": CHALLENGER_VERSION, "incumbent_account": name, "start_cash": round(sch.engine.x.equity() / 100, 2),
                  "live_from": now.strftime("%Y-%m-%dT%H:%M:00"),
                  "contest_from": (first_day or (pd.Timestamp(now.date()) + pd.offsets.BDay(1)).date()).isoformat(),
                  "symbols": syms, "note": "forward contest: sessions counted from contest_from (first full session)"}
            from nseql.screening.contest import freeze_forward
            cm["manifest"] = freeze_forward(cm)              # frozen at inception, before the first contest session
            cm["manifest_sha256"] = cm["manifest"]["sha256"]
        ch = MinuteScheduler(croot, syms, kill=st.kill, mode="live", calendar=_calendar(), live_from=cm["live_from"],
                             experiments_dir=st.exp_dir, portfolio=challenger_rules(cm["start_cash"]), engine_factory=factory())
        if not cf.exists():
            croot.mkdir(parents=True, exist_ok=True)
            cf.write_text(json.dumps(cm))
            today = now.strftime("%Y-%m-%dT09:15:00")             # today's bars so far build its opening range (no past trading)
            with sch.store._lock:
                rows = sch.store.db.execute("SELECT symbol, ts, open, high, low, close, volume FROM events WHERE ts > ? AND late = 0",
                                            (today,)).fetchall()
            if rows:
                ch.ingest([{"symbol": r[0], "ts": pd.Timestamp(r[1]), "open": r[2], "high": r[3], "low": r[4], "close": r[5], "volume": r[6]}
                           for r in rows], source="incumbent's stored bars (opening range)")
                ch.run_cycle()
        sch.followers.append(ch)
        screening["challenger"] = (ch, cm)
        _register(ch, {"root": str(croot), "mode": "live", "account": croot.name, "challenger": CHALLENGER_VERSION}, activate=False)
        log(f"challenger {CHALLENGER_VERSION}: paper account {croot.name} (start cash {cm['start_cash']:,.2f}), contest from {cm['contest_from']}")

    def _attach_shadow(sch, name: str, syms: list[str], log) -> None:
        """Prospective shadow portfolio B (uncertainty-aware, brain_comparison.py): its own capital, limits, execution and
        accounting, fed the incumbent's exact bars every minute. Decisions are frozen as they happen; nothing here trades
        real money or changes the incumbent. Hypothetical by construction: reported separately from the account."""
        from nseql.screening import brain_comparison as BC
        from nseql.screening.execution import EXECUTION_VERSION
        from nseql.screening.scheduler import MinuteScheduler
        root = st.exp_dir / "screening" / f"{name}_shadow_B_{BC.VERSION.replace('.', '_')}_x{EXECUTION_VERSION.replace('.', '')}"
        cf = root / "live.json"
        now = datetime.now()
        if cf.exists():
            cm = json.loads(cf.read_text())
        else:
            cm = {"shadow": "B", "variant": "uncertainty-aware", "incumbent_account": name, "start_cash": round(sch.engine.x.equity() / 100, 2),
                  "live_from": now.strftime("%Y-%m-%dT%H:%M:00"), "symbols": syms, "version": BC.VERSION,
                  "note": "prospective shadow paper portfolio; hypothetical, never mixed with the account's results"}
        shadow = MinuteScheduler(root, syms, kill=st.kill, mode="live", calendar=_calendar(), live_from=cm["live_from"],
                                 experiments_dir=st.exp_dir, portfolio=BC.rules("B", cm["start_cash"]))
        if not cf.exists():
            root.mkdir(parents=True, exist_ok=True)
            cm["rules"] = BC.rules("B", cm["start_cash"]).to_dict()
            cf.write_text(json.dumps(cm))
        sch.followers.append(shadow)
        screening["shadow_B"] = (shadow, cm)
        log(f"shadow portfolio B ({cm['variant']}): {root.name} (start cash {cm['start_cash']:,.2f}) from {cm['live_from']}")
        # forward B0 (review of 76d019b: missing): A's ranking at B's trade count and ticket size, calibrated on the
        # historical validation's DEVELOPMENT sessions and frozen at start, so forward "B beats A" can be told apart from
        # "B trades less or smaller". Without a historical run there are no calibrated parameters: it waits, said plainly.
        from nseql.screening import history_validation as H
        r0 = root.parent / f"{name}_shadow_B0_{BC.VERSION.replace('.', '_')}_x{EXECUTION_VERSION.replace('.', '')}"
        c0 = r0 / "live.json"
        if c0.exists():
            m0 = json.loads(c0.read_text())
        else:
            rep = (H.latest(st.exp_dir) or {}).get("report") or {}
            v = rep.get("variants") or {}
            if not v.get("rules", {}).get("B0"):
                log("shadow B0: waits for the first historical validation (needs development-calibrated trade count and size)")
                return
            m0 = {"shadow": "B0", "variant": "matched control", "incumbent_account": name, "start_cash": cm["start_cash"],
                  "live_from": now.strftime("%Y-%m-%dT%H:%M:00"), "symbols": syms, "version": BC.VERSION,
                  "calibration": {"history_run": rep.get("run"), "entries_per_day": v.get("B_entries_per_day"),
                                  "size_ratio": v.get("B_size_ratio"), "calibrated_on": v.get("B0_calibrated_on")},
                  "note": "prospective matched control; hypothetical, never mixed with the account's results"}
        cal = m0["calibration"]
        rules0 = BC.rules("B0", m0["start_cash"], max(1, round(cal.get("entries_per_day") or 1)), cal.get("size_ratio"))
        b0 = MinuteScheduler(r0, syms, kill=st.kill, mode="live", calendar=_calendar(), live_from=m0["live_from"],
                             experiments_dir=st.exp_dir, portfolio=rules0)
        if not c0.exists():
            r0.mkdir(parents=True, exist_ok=True)
            m0["rules"] = rules0.to_dict()
            c0.write_text(json.dumps(m0))
        sch.followers.append(b0)
        screening["shadow_B0"] = (b0, m0)
        log(f"shadow portfolio B0 (matched control): {r0.name} from {m0['live_from']}, calibrated on {cal.get('calibrated_on')}")

    def _review_busy() -> bool:
        """The daily review waits while a session is on (09:00-15:35 IST on a trading day): the live bot keeps the CPU."""
        now = datetime.now(views.IST).replace(tzinfo=None)
        return _calendar().is_session(now.date()) and 9 * 60 <= now.hour * 60 + now.minute < 15 * 60 + 35

    from nseql.screening.daily_review import ReviewQueue
    reviews = ReviewQueue(st.exp_dir, busy=_review_busy, after=lambda: _integrity_enforce() if screening.get("sch") is not None else None,
                          log=lambda m: print(f"[review] {datetime.now():%Y-%m-%d %H:%M:%S} {m}", flush=True))
    app.state.reviews = reviews

    def _start_live_screening() -> None:
        """Unattended: log in to Angel One, fetch daily history once, warm up, then screen every minute.
        Paper orders only from the live start (kept across restarts). Errors are visible in /screening/status."""
        from nseql.data.adapters.angelone import credentials_present, missing_credentials, resolve as angel_resolve
        from nseql.screening.feeds import BrokerMinutePoller, warm_up
        from nseql.screening.scheduler import MinuteScheduler
        screening["live"] = {"state": "starting", "broker": "angelone"}
        log = lambda msg: print(f"[live-screening] {datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)   # goes to experiments/logs/api.log
        log("starting: logging in to Angel One")
        try:
            if not credentials_present():
                raise RuntimeError(f"Angel One credentials missing in .env: {', '.join(missing_credentials())}")
            api = _angel_api()
            api.ensure_login()
            master = api.instruments(st.exp_dir)
            tokens, missing = angel_resolve(master, _watchlist())
            index = [t for t in tokens if t.get("kind") == "INDEX"]
            tokens = [t for t in tokens if t.get("kind") != "INDEX"]       # an index is context, never a tradable paper position
            if index:
                log(f"not traded (index, context only): {', '.join(t['symbol'] for t in index)}")
            if missing:
                from nseql.data.adapters.angelone import suggest
                for w in missing:
                    log(f"not found at Angel One: {w}; close matches: {', '.join(suggest(master, w)) or 'none'} (edit the watchlist)")
            if not tokens:
                raise RuntimeError(f"none of the watchlist symbols were found at Angel One: {missing}")
            from nseql.screening.execution import LIVE_RULES_VERSION, PortfolioRules
            capital = float(os.environ.get("NSEQL_PAPER_CAPITAL") or PortfolioRules.capital)
            if capital < 10_000:
                raise RuntimeError(f"NSEQL_PAPER_CAPITAL must be at least 10000 (got {capital:g})")
            # each starting capital is its own paper account: a new amount starts from scratch, it never inherits
            # another account's cash or positions; NSEQL_LIVE_RUN names a fresh account explicitly
            from nseql.screening.registry import REGISTRY_VERSION
            # a new strategy list (registry version) also opens a fresh account: old checkpoints cannot be resumed
            # ... and so does a new set of live trading rules (1.1: churn limits, index not traded)
            name = os.environ.get("NSEQL_LIVE_RUN") or ("live_angelone" + ("" if capital == PortfolioRules.capital else f"_{int(capital)}")
                                                        + ("" if REGISTRY_VERSION == 1 else f"_r{REGISTRY_VERSION}")
                                                        + f"_v{LIVE_RULES_VERSION.replace('.', '')}")
            if not name.replace("_", "").replace("-", "").isalnum():
                raise RuntimeError("NSEQL_LIVE_RUN may contain only letters, digits, '-' and '_'")
            root = st.exp_dir / "screening" / name
            root.mkdir(parents=True, exist_ok=True)
            lf = root / "live.json"
            first = not lf.exists()
            live_from = json.loads(lf.read_text())["live_from"] if not first else datetime.now().strftime("%Y-%m-%dT%H:%M:00")
            # a new rules version continues the same money and track record (operator: "continue with same money")
            carried = None
            if first and not os.environ.get("NSEQL_LIVE_RUN"):
                from nseql.screening.carry import CarryError, carry_state, find_previous
                prev = find_previous(st.exp_dir / "screening", name)
                if prev is not None:
                    try:
                        carried = carry_state(prev)
                    except CarryError as e:
                        raise RuntimeError(str(e)) from None
            old = {} if first else json.loads(lf.read_text())
            start_cash = float(carried["cash_inr"]) if carried else float(old.get("start_cash") or capital)
            original = float((carried or {}).get("original_capital") or old.get("original_capital") or capital)
            syms = [x["symbol"] for x in tokens]
            if not first and json.loads(lf.read_text()).get("capital", PortfolioRules.capital) != capital:
                raise RuntimeError(f"paper account '{name}' was started with a different capital; set NSEQL_LIVE_RUN to a new name to start fresh")
            poller = BrokerMinutePoller(tokens, _angel_api)
            if os.environ.get("NSEQL_FEED", "stream").lower() == "poll":
                feed = poller                                            # operator opt-out: candle polling only
            else:                                                        # 2026-12-03: getCandleData refused 50% of requests;
                from nseql.screening.stream import HybridMinuteFeed, SmartStream   # push ticks, polling only as fallback
                feed = HybridMinuteFeed(SmartStream(tokens, _angel_api()), poller)
            sch = MinuteScheduler(root, syms, None, feed=feed, kill=st.kill, mode="live",
                                  calendar=_calendar(), live_from=live_from, experiments_dir=st.exp_dir, portfolio=PortfolioRules.live(start_cash))
            if first:
                lf.write_text(json.dumps({"live_from": live_from, "symbols": syms, "not_found": missing, "capital": capital, "account": name,
                                          "start_cash": start_cash, "original_capital": original,
                                          "carried_from": {k: v for k, v in (carried or {}).items() if k != "evidence"} or None}))
                if carried:
                    from nseql.screening.carry import apply_evidence, save_inherited
                    n_ev = apply_evidence(sch, carried["evidence"])
                    save_inherited(root, carried)
                    log(f"continuing from {carried['from_account']}: cash {start_cash:,.2f} (as of {carried['as_of']}), "
                        f"track record of {carried['round_trips']} round trips for {n_ev} strategies; original capital {original:,.0f}")
                    reg.audit("system", "LIVE_ACCOUNT_CONTINUED", account=name, from_account=carried["from_account"], cash_inr=start_cash,
                              round_trips=carried["round_trips"], strategies=n_ev)
                screening["live"]["warm_up"] = warm_up(sch, api, tokens, days=5)
            meta = {"root": str(root), "symbols": syms, "configs": None, "mode": "live", "broker": "angelone", "live_from": live_from,
                    "synthetic": False, "not_found": missing, "capital": capital, "account": name, "rules_version": LIVE_RULES_VERSION,
                    "start_cash": start_cash, "original_capital": original}
            (st.exp_dir / "screening" / "current.json").write_text(json.dumps(meta))
            sch.news_count = lambda sym, t: (st.news_watch.symbol_count(sym, t) if getattr(st, "news_watch", None) else None)   # journal context
            _register(sch, meta, activate=True)
            if os.environ.get("NSEQL_CHALLENGER", "on").lower() not in ("off", "false", "0"):
                try:
                    _attach_challenger(sch, name, syms, log)
                except Exception as e:      # noqa: BLE001 - the challenger never stops the incumbent
                    log(f"challenger not started: {type(e).__name__}: {e}")
            if os.environ.get("NSEQL_SHADOW_B", "on").lower() not in ("off", "false", "0"):
                try:
                    _attach_shadow(sch, name, syms, log)
                except Exception as e:      # noqa: BLE001 - a shadow portfolio never stops the incumbent
                    log(f"shadow portfolio B not started: {type(e).__name__}: {e}")
            sch.on_session_close = lambda day, _n=name: reviews.submit(_n, day)     # automatic daily review after 15:30
            sch.start()

            def _review_watch():
                """After the close, every 10 minutes: queue any finished session without a review (a missing 15:30 candle
                or an outage must not leave a day without its review and RCA)."""
                while True:
                    time.sleep(600)
                    try:
                        if datetime.now(views.IST).strftime("%H:%M") >= "15:40":
                            reviews.catch_up()
                    except Exception as e:      # noqa: BLE001
                        log(f"daily review watch: {type(e).__name__}: {e}")
            threading.Thread(target=_review_watch, name="review-watch", daemon=True).start()
            try:
                q = reviews.catch_up()
                if q:
                    log(f"daily review: queued {', '.join(d for _, d in q)} (runs after the close, one at a time)")
            except Exception as e:      # noqa: BLE001
                log(f"daily review catch-up failed: {type(e).__name__}: {e}")
            screening["live"].update(state="running", symbols=len(syms), live_from=live_from, not_found=missing, capital=capital, account=name)
            log(f"running: {len(syms)} symbols, {len(sch.reg):,} configurations, paper account {name} (capital {capital:,.0f}, rules {LIVE_RULES_VERSION}), "
                f"paper orders from {live_from}" + (f"; not found: {', '.join(missing)}" if missing else ""))
            _integrity_watch()
            _history_watch()
            reg.audit("system", "LIVE_SCREENING_STARTED", broker="angelone", symbols=len(syms), live_from=live_from, account=name,
                      rules_version=LIVE_RULES_VERSION, rules=PortfolioRules.live(capital).to_dict())
        except Exception as e:                      # reported, never crashes the API
            screening["live"].update(state="error", error=f"{type(e).__name__}: {e}")
            log(f"ERROR: could not start: {type(e).__name__}: {e}")
            st.notify("feed", f"Live screening could not start: {type(e).__name__}: {e}")
            return
        hist = "angel_daily"                         # daily history for backtests, once; a failure here does not stop screening
        if not (st.data_dir / hist).exists():
            try:
                from datetime import date as _date

                from nseql.data.adapters.angel_import import import_angel
                screening["live"]["history"] = "downloading 2 years of daily candles"
                from nseql.data.adapters.angelone import AngelHistorical as _AH
                from nseql.screening.history_validation import IMPORT_PACING
                bulk = _AH(session_dir=st.exp_dir, **IMPORT_PACING)          # a one-off bulk download may be patient
                ds, _ = import_angel(bulk, [s for s in syms if s != "NIFTY50"], _date.today().replace(year=_date.today().year - 2), _date.today(),
                                     st.data_dir, hist, licence="Angel One SmartAPI, personal research", cache_dir=st.exp_dir,
                                     progress=lambda *_: None)
                screening["live"]["history"] = f"dataset {ds.id}: {len(ds.instruments)} instruments"
            except Exception as e:
                screening["live"]["history"] = f"download failed: {type(e).__name__}: {e} (will retry at the next start)"


    def _need_screening():
        sch = _screening_open()
        if sch is None:
            raise HTTPException(404, "no screening run yet: start a replay (POST /screening/replay), or set NSEQL_LIVE_SCREENING=angelone "
                                     "for the Angel One 1-minute polling feed (mock-tested, not yet verified against the real service)")
        return sch

    @api.get("/screening/runs")
    def screening_runs():
        """Every screening run this API knows, with its identity; exactly one is active on the dashboard."""
        _screening_open()
        act = screening.get("meta")
        return clean({"runs": [{"run_id": rid, "mode": m.get("mode"), "account": Path(m["root"]).name, "active": m is act,
                                "watermark": sch.watermark, "running": sch._thread is not None and sch._thread.is_alive(),
                                "synthetic": m.get("synthetic")} for rid, (sch, m) in screening["runs"].items()]})

    @api.get("/screening/status")
    def screening_status(run: str = ""):
        live = screening.get("live")
        if run:
            if run not in screening["runs"]:
                raise HTTPException(404, f"unknown run {run!r}; see /screening/runs")
            sch, meta = screening["runs"][run]
        else:
            sch, meta = _screening_open(), screening.get("meta")
        if sch is None:
            return clean({"started": False, "live": live or {"state": "off", "how": "set NSEQL_LIVE_SCREENING=angelone and the ANGEL_* keys in .env"},
                          "outdated_run": screening.get("outdated"), "live_trading": False})
        return clean({"started": True, **sch.status(), "run_id": _run_id(meta), "run": meta, "live": live})

    @api.get("/screening/summary")
    def screening_summary():
        sch = _need_screening()
        db = sch.store.db
        reg_ = sch.reg
        by_h = {}
        for h in ("intraday", "swing"):
            mask = reg_.intraday if h == "intraday" else ~reg_.intraday
            last = sch.engine.last_eval[mask]
            by_h[h] = {"registered": int(mask.sum()), "evaluated_ever": int((last >= 0).sum()),
                       "evaluated_last_minute": int((last == sch.engine.last_minute).sum()) if sch.engine.last_minute >= 0 else 0,
                       "open_positions": int(((sch.engine.pos == 1) & mask).sum()), "pending_orders": int(((sch.engine.pend != 0) & mask).sum())}
        pnl = {r[0]: {"filled": r[1], "realized_inr": (r[2] or 0) / 100, "charges_inr": (r[3] or 0) / 100}
               for r in db.execute("SELECT horizon, COUNT(*), SUM(realized_paise), SUM(charges_paise) FROM paper_orders WHERE status='filled' GROUP BY horizon")}
        lat = [r[0] for r in db.execute("SELECT latency_ms FROM cycles WHERE status='processed' ORDER BY minute DESC LIMIT 375")]
        return clean({"horizons": by_h, "paper": pnl, "decisions": dict(db.execute("SELECT decision, COUNT(*) FROM signals GROUP BY decision").fetchall()),
                      "buy_allocation": dict(db.execute("SELECT COALESCE(alloc_status, 'not recorded'), COUNT(*) FROM signals WHERE decision='BUY' "
                                                        "GROUP BY 1").fetchall()),
                      "latency_ms_recent": {"p50": float(np.percentile(lat, 50)), "p99": float(np.percentile(lat, 99)), "n": len(lat)} if lat else None,
                      "run": screening.get("meta"), "watermark": sch.watermark,
                      "note": "Forward PAPER ledger of the screening loop: simulated fills from the next minute "
                              + ("(volume-capped, with spread and impact) in one shared capital pot" if sch.engine.x.rules else "at the open, Rs 1,00,000 per configuration")
                              + ", dated charges. Not historical research results and not real orders."})

    _brain_cache: dict = {}

    def _brain_status() -> dict:
        """Learning Brain status from its own benchmark KPIs (cached 60 s). Storing results is not learning:
        'improving' is claimed only when the KPI the brain defines for out-of-sample lift is met."""
        if _brain_cache.get("at", 0) > time.time() - 60:
            return _brain_cache["v"]
        try:
            sm = brain.summary()
            k = {r["key"]: r["status"] for r in sm.get("kpis", [])}
            v = {"memory_episodes": sm["memory"]["episodes"], "champion": sm.get("champion"), "kpis": k,
                 "verdict": "out-of-sample improvement shown" if k.get("oos_lift") == "met" else
                            ("no reliable out-of-sample improvement yet" if k.get("oos_lift") == "not met" else "not benchmarked yet")}
        except Exception as e:  # noqa: BLE001 - the overview must render even if the brain store is unreadable
            v = {"error": f"{type(e).__name__}: {e}", "verdict": "unavailable"}
        _brain_cache.update(at=time.time(), v=v)
        return v

    def _readiness() -> list[dict]:
        """Each module's readiness from live runtime state. Nothing is assumed: unknown is reported as such."""
        from nseql.data.adapters.angelone import missing_credentials
        from nseql.screening.provenance import verification_status
        sch = _screening_open()
        rows = [{"module": "API", "status": "ready", "detail": f"up {round(time.time() - st.started)} s"}]
        if sch is None:
            live = screening.get("live") or {}
            rows.append({"module": "Screening loop", "status": "blocked" if live.get("state") == "error" else "idle",
                         "detail": live.get("error") or "no run yet (start a replay or the Angel One feed)"})
        else:
            lc = sch.last_cycle or {}
            lms = [v for v in (lc.get("latency_ms") or []) if v is not None]
            rows.append({"module": "Screening loop", "status": "degraded" if sch.overruns or lc.get("error") else "ready",
                         "detail": f"{len(sch.reg):,} configurations; last minute {sch.watermark or 'none'}; overruns {sch.overruns}"
                                   + (f"; slowest minute in last cycle {max(lms):.0f} ms" if lms else "")
                                   + (f"; last cycle failed: {lc['error']}" if lc.get("error") else "")})
            ds = sch.provenance()
            rows.append({"module": "Market data", "status": "degraded" if ds.get("stale") else ("ready" if ds.get("verified") or not ds.get("live") else "unverified"),
                         "detail": ds.get("label", "")})
            fh = sch.feed_health()
            if fh:
                rows.append({"module": "Feed health", "status": "degraded" if fh["degraded"] or fh["stale_symbols"] or fh["errors"] else "ready",
                             "detail": f"{fh['symbols']} symbols, capacity {fh['capacity_per_minute']}/min"
                                       + (f", rotation every {fh['rotation_minutes']} min" if fh["degraded"] else "")
                                       + (f", {len(fh['stale_symbols'])} stale" if fh["stale_symbols"] else "") + (f", {fh['errors']} errors" if fh["errors"] else "")})
        miss = missing_credentials()
        vs = verification_status(st.exp_dir)
        rows.append({"module": "Angel One adapter", "status": "ready" if vs["verified"] else ("unverified" if not miss else "not configured"),
                     "detail": vs["detail"] if not miss else f"missing {', '.join(miss)}"})
        ok, why = sandbox.isolation_status()
        rows.append({"module": "Research sandbox", "status": "ready" if ok else "blocked", "detail": why})
        rows.append({"module": "AI analyst (LLM)", "status": "ready" if llm_mod.credentials_present() else "not configured",
                     "detail": llm_mod.MODEL if llm_mod.credentials_present() else "rule-based analyst in use (no ANTHROPIC_API_KEY)"})
        b = _brain_status()
        rows.append({"module": "Learning Brain", "status": "unavailable" if "error" in b else "ready", "detail": b.get("error") or b["verdict"]})
        rows.append({"module": "Kill switch", "status": "engaged" if st.kill.engaged else "ready",
                     "detail": st.kill.reason or "clear" if st.kill.engaged else "clear; engage from the Risk page or the Deck"})
        rows.append({"module": "Live order routing", "status": "disabled", "detail": "LIVE_TRADING_ENABLED=false; no agent can change it"
                     if not st.settings.live_trading_enabled else "flag set in the environment; the live gate still requires human authorisation"})
        from nseql.screening.data_audit import update_status
        up = update_status(st.exp_dir)
        rows.append({"module": "Self-update", "status": up["status"], "detail": up["detail"]})
        n = st.notifier.status()
        tg, wa = n["channels"]["telegram"], n["channels"]["whatsapp"]
        rows.append({"module": "Telegram alerts", "status": "configured" if tg["configured"] else "not configured",
                     "detail": "outbound only; " + (f"{tg['recipients']} chat(s)" if tg["configured"] else "set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")})
        rows.append({"module": "WhatsApp notifications", "status": "unverified" if wa["configured"] else "not configured", "detail": wa["status"]})
        return rows

    @api.get("/readiness")
    def readiness():
        return clean({"modules": _readiness(), "note": "Derived from live runtime state at request time; 'unverified' = mock-tested only."})

    @api.get("/screening/overview")
    def screening_overview():
        """Everything the Strategy Monitor and the Deck show about the loop, from stored results only."""
        sch = _need_screening()
        db, e, x = sch.store.reader(), sch.engine, sch.engine.x       # read-only: never blocks the minute loop
        q1 = lambda sql, *a: db.execute(sql, a).fetchone()[0]
        last = e.last_minute
        cyc = db.execute("SELECT status, COUNT(*) FROM cycles GROUP BY status").fetchall()
        lat = [r[0] for r in db.execute("SELECT latency_ms FROM cycles WHERE status='processed' ORDER BY minute DESC LIMIT 375")]
        lag = [r[0] for r in db.execute("SELECT lag_s FROM cycles WHERE status='processed' AND mode != 'warmup' ORDER BY minute DESC LIMIT 375") if r[0] is not None]
        snap = x.snapshot()
        alloc = snap["allocation"]
        eq = snap["equity_inr"]
        from nseql.screening.metrics import account_figures, reason_category, session_decisions
        meta_ = screening.get("meta") or {}
        today_ = datetime.now(views.IST).strftime("%Y-%m-%d")
        last_day = db.execute("SELECT substr(MAX(minute),1,10) FROM cycles WHERE status='processed'").fetchone()[0] or today_
        fig = account_figures(sch, meta_, today_)
        start_cap = fig["starting_capital"]
        session = _session_cached(sch, db, last_day, meta_.get("live_from"), today_)
        by_cat: dict[str, int] = {}
        for why, n in db.execute("SELECT reason, SUM(n) FROM refusals GROUP BY reason").fetchall():
            c = reason_category(why)
            by_cat[c] = by_cat.get(c, 0) + int(n)
        refused = dict(sorted(by_cat.items(), key=lambda kv: -kv[1]))
        realised = db.execute("SELECT COALESCE(SUM(realized_paise), 0), COALESCE(SUM(charges_paise), 0) FROM paper_orders WHERE side='SELL'").fetchone()
        charges_all = q1("SELECT COALESCE(SUM(charges_paise), 0) FROM paper_orders")
        return clean({
            "data_source": sch.provenance(), "feed_health": sch.feed_health(),
            "configurations": {"registered": len(sch.reg), "evaluated_last_cycle": int((e.last_eval == last).sum()) if last >= 0 else 0,
                               "evaluated_ever": int((e.last_eval >= 0).sum()),
                               "qualified": alloc["qualified_configs"], "with_forward_evidence": alloc["configs_with_evidence"],
                               "unverified": len(sch.reg) - alloc["qualified_configs"],
                               "qualified_rule": f"at least {x.alloc.cfg.min_trades} forward round trips in this paper ledger and a positive shrunk mean net return"},
            "cycles": {"by_status": dict(cyc), "missed_minutes": sum(n for s_, n in cyc if s_ != "processed"), "overruns": sch.overruns,
                       "latency_ms": {"p50": float(np.percentile(lat, 50)), "p99": float(np.percentile(lat, 99)), "max": float(max(lat))} if lat else None,
                       "lag_s": {"p50": float(np.percentile(lag, 50)), "max": float(max(lag))} if lag else None},
            "signals": {"by_decision": dict(db.execute("SELECT decision, COUNT(*) FROM signals GROUP BY decision").fetchall()),
                        "buy_allocation": dict(db.execute("SELECT COALESCE(alloc_status, 'not recorded'), COUNT(*) FROM signals WHERE decision='BUY' GROUP BY 1").fetchall()),
                        "refusal_reasons": refused,
                        "refusal_reasons_note": "all-time totals by recorded reason category; 'warm-up history' = historical bars before the live "
                                                "start (never tradable)",
                        "latest_session": session},
            "capital": {"equity_inr": eq, "starting_capital_inr": start_cap, "cash_inr": snap["cash_inr"], "reserved_inr": snap["reserved_inr"],
                        "gross_exposure_inr": snap["gross_exposure_inr"],
                        "utilisation_pct": round(100 * (snap["gross_exposure_inr"] + snap["reserved_inr"]) / eq, 2) if eq else None,
                        "open_positions": snap["open_positions"], "halted_today": snap["halted_today"]},
            "paper_performance": {"equity_change_inr": fig["pnl_since_start"], "pnl_today_inr": fig["pnl_today"], "windows": fig["windows"],
                                  "realised_after_charges_inr": realised[0] / 100, "charges_paid_inr": charges_all / 100,
                                  "note": "simulated fills on " + sch.provenance().get("label", "unknown data") + "; not real trading results"},
            "allocation": alloc, "learning_brain": _brain_status(),
            "failures": {"feed_status": getattr(sch.feed, "status", None), "feed_errors": dict(list(getattr(sch.feed, "errors", {}).items())[:20]),
                         "event_conflicts": q1("SELECT COUNT(*) FROM event_conflicts"), "late_events": q1("SELECT COUNT(*) FROM events WHERE late=1"),
                         "portfolio_events": [dict(r) for r in db.execute("SELECT ts, event FROM portfolio_events ORDER BY ts DESC LIMIT 10")],
                         "live": screening.get("live")},
            "recovery": sch.recovery, "readiness": _readiness(),
        })

    # ------------------------------------------------------------------ V6: platform status, Command Center, Strategy Universe
    from nseql.analytics import planning as plan_mod
    from nseql.api import views
    from nseql.data.funds import FundStore
    from nseql.research import copilot as copilot_mod
    from nseql.screening import universe as uni

    @api.get("/platform/status")
    def platform_status(request: Request):
        sch = _screening_open()
        rd = _readiness()
        return clean({"data_source": sch.provenance() if sch is not None else {"kind": "none", "label": "No market data attached", "live": False},
                      "market": views.market_session(_calendar()), "kill_switch": {"engaged": st.kill.engaged, "reason": st.kill.reason},
                      "live_trading_enabled": st.settings.live_trading_enabled, "role": request.state.role, "auth_required": not insecure_local,
                      "modules": {"ready": sum(m["status"] == "ready" for m in rd), "total": len(rd),
                                  "attention": [m["module"] for m in rd if m["status"] in ("blocked", "degraded", "engaged", "unavailable")]},
                      "last_candle": sch.watermark if sch is not None else None, "run_id": _run_id(screening["meta"]) if screening.get("meta") else None,
                      "version": code_version()})

    @api.get("/command-center")
    def command_center():
        sch = _screening_open()
        try:
            bstate = brain.versions.state()
        except Exception:  # noqa: BLE001 - the page renders without the brain section
            bstate = {}
        return clean(views.command_center(st=st, sch=sch, reg=reg, brain_status=_brain_status(), brain_state=bstate, readiness=_readiness(),
                                          calendar=_calendar(), universe_summary=uni.summary(sch) if sch is not None else None,
                                          sandbox_status=sandbox.isolation_status(), meta=screening.get("meta")))

    @api.get("/universe/summary")
    def universe_summary():
        return clean(uni.summary(_need_screening(), reg))

    @api.get("/universe/configs")
    def universe_configs(family: str = "", timeframe: str = "", horizon: str = "", symbol: str = "", stage: str = "", q: str = "",
                         sort: str = "trades", desc: bool = True, limit: int = 100, offset: int = 0):
        if stage and stage not in uni.STAGES:
            raise HTTPException(400, f"stage must be one of {', '.join(uni.STAGES)}")
        return clean(uni.page(_need_screening(), family=family, timeframe=timeframe, horizon=horizon, symbol=symbol, stage=stage, q=q,
                              sort=sort, desc=desc, limit=min(max(limit, 1), 500), offset=max(offset, 0)))

    @api.get("/universe/configs/{config_id}")
    def universe_dossier(config_id: str):
        d = uni.dossier(_need_screening(), config_id, reg)
        if d is None:
            raise HTTPException(404, f"no configuration {config_id} in the current screening run")
        return clean(d)

    class _CopilotCtx:
        reg = st.registry
        news = staticmethod(lambda: getattr(st, "news_watch", None))
        sch = staticmethod(_screening_open)
        readiness = staticmethod(_readiness)
        brain_status = staticmethod(_brain_status)
        features = staticmethod(lambda: FEATURES)
        evidence = staticmethod(lambda: _evidence())

    @api.get("/copilot/ask")
    def copilot_ask(q: str, page: str = ""):
        if not q.strip() or len(q) > 500:
            raise HTTPException(400, "ask a question of 1-500 characters")
        out = copilot_mod.answer(q, _CopilotCtx)
        return clean({**out, "question": q, "page": page})

    @api.get("/copilot/suggestions")
    def copilot_suggestions():
        return {"questions": [q for _, q in copilot_mod.SUPPORTED]}

    # ------------------------------------------------------------------ V6: investment planning (projections at user-assumed returns)
    def _pv(fn, *a, **k):
        try:
            return clean(fn(*a, **k))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @api.get("/planning/sip")
    def planning_sip(monthly: float, years: float, annual_return: float, step_up: float = 0.0):
        return _pv(plan_mod.project_sip, monthly, int(round(years * 12)), annual_return, step_up=step_up)

    @api.get("/planning/lumpsum")
    def planning_lumpsum(amount: float, years: float, annual_return: float):
        return _pv(plan_mod.project_lumpsum, amount, years, annual_return)

    @api.get("/planning/swp")
    def planning_swp(corpus: float, monthly: float, annual_return: float, step_up: float = 0.0, years: float = 50):
        return _pv(plan_mod.project_swp, corpus, monthly, annual_return, months=int(round(years * 12)), step_up=step_up)

    @api.get("/planning/stp")
    def planning_stp(corpus: float, monthly: float, source_return: float, target_return: float):
        return _pv(plan_mod.project_stp, corpus, monthly, source_return, target_return)

    @api.get("/planning/goal")
    def planning_goal(target_today: float, years: float, annual_return: float, inflation: float = 0.06, existing: float = 0.0, step_up: float = 0.0):
        return _pv(plan_mod.goal_plan, target_today, years, annual_return, inflation, existing=existing, step_up=step_up)

    # ------------------------------------------------------------------ V6: mutual funds (daily NAVs, AMFI files)
    funds = FundStore(st.data_dir)

    @api.get("/funds/status")
    def funds_status():
        return clean({**funds.status(), "source": "AMFI NAV files imported by the operator",
                      "how": "nseql import-amfi <NAVAll.txt or NAV history files>, or POST /api/funds/import with the file text"})

    @api.get("/funds/schemes")
    def funds_schemes(q: str = "", category: str = "", plan: str = "", limit: int = 50, offset: int = 0):
        return clean(funds.search(q, category, plan, min(max(limit, 1), 200), max(offset, 0)))

    @api.get("/funds/schemes/{code}")
    def funds_scheme(code: str, start: str | None = None, end: str | None = None):
        sc = funds.scheme(code)
        if sc is None:
            raise HTTPException(404, f"no scheme {code}")
        d, v = funds.series(code, start, end)
        step = max(1, len(d) // 600)
        return clean({"scheme": sc, "analytics": plan_mod.nav_analytics(d, v), "series": {"dates": [x.isoformat() for x in d[::step]], "nav": v[::step]},
                      "provenance": {"source": "AMFI published NAV", "points": len(d), "period": [d[0].isoformat(), d[-1].isoformat()] if d else None}})

    @api.get("/funds/schemes/{code}/sip")
    def funds_sip(code: str, monthly: float, start: str, end: str, day: int = 1, step_up: float = 0.0, exit_load: float = 0.0):
        d, v = funds.series(code)
        if not d:
            raise HTTPException(404, f"no NAVs for scheme {code}")
        return _pv(plan_mod.sip_on_nav, d, v, monthly, date.fromisoformat(start), date.fromisoformat(end), day=day, step_up=step_up, exit_load=exit_load)

    class FundImportIn(BaseModel):
        text: str = Field(max_length=60_000_000)
        file: str = "upload"

    @api.post("/funds/import")
    def funds_import(body: FundImportIn):
        try:
            out = funds.import_text(body.text, file=body.file)
        except ValueError as e:
            raise HTTPException(400, str(e))
        reg.audit("operator", "FUNDS_IMPORT", file=body.file, **{k: out[k] for k in ("schemes", "rows", "new_navs", "skipped")})
        return out

    def _page(table: str, order: str, where: dict, limit: int, offset: int):
        try:
            return clean(_need_screening().store.page(table, where=where, order=order, limit=min(max(limit, 1), 500), offset=max(offset, 0)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @api.get("/screening/configs")
    def screening_configs(horizon: str = "", family: str = "", timeframe: str = "", symbol: str = "", limit: int = 50, offset: int = 0):
        return _page("configs", "idx", {"horizon": horizon, "family": family, "timeframe": timeframe, "symbol": symbol}, limit, offset)

    def _day(col: str, day: str) -> list:
        if not day:
            return []
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise HTTPException(400, "day must be YYYY-MM-DD")
        return [(f"substr({col},1,10) = ?", [day])]

    @api.get("/screening/signals")
    def screening_signals(horizon: str = "", symbol: str = "", decision: str = "", config_id: str = "", alloc_status: str = "",
                          day: str = "", reason: str = "", warmup: str = "", limit: int = 50, offset: int = 0):
        """day: IST session (YYYY-MM-DD); reason: a recorded-reason category (metrics.CATEGORIES); warmup: 'only' / 'exclude'."""
        from nseql.screening.metrics import category_sql
        extra = _day("bar_ts", day)
        if reason:
            try:
                extra.append(category_sql(reason))
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
        if warmup == "only":
            extra.append(("alloc_reason LIKE ?", ["warm-up%"]))
        elif warmup == "exclude":
            extra.append(("COALESCE(alloc_reason, '') NOT LIKE ?", ["warm-up%"]))
        try:
            return clean(_need_screening().store.page("signals", where={"horizon": horizon, "symbol": symbol, "decision": decision, "config_id": config_id,
                                                                       "alloc_status": alloc_status}, order="bar_ts DESC, config_id",
                                                      limit=min(max(limit, 1), 500), offset=max(offset, 0), extra=extra))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @api.get("/screening/orders")
    def screening_orders(horizon: str = "", status: str = "", symbol: str = "", side: str = "", config_id: str = "", day: str = "",
                         limit: int = 50, offset: int = 0):
        return clean(_need_screening().store.page("paper_orders", where={"horizon": horizon, "status": status, "symbol": symbol, "side": side,
                                                                          "config_id": config_id}, order="decided_at DESC, order_key",
                                                  limit=min(max(limit, 1), 500), offset=max(offset, 0), extra=_day("decided_at", day)))

    news_desk: dict = {}

    @api.get("/news")
    def news(limit: int = 30, topic: str = "", refresh: bool = False):
        """World and market headlines from public RSS feeds (fetched by this machine, cached 10 minutes)."""
        from nseql.data.news import NewsDesk
        if "desk" not in news_desk:
            news_desk["desk"] = NewsDesk(st.exp_dir)
        return clean(news_desk["desk"].headlines(min(max(limit, 1), 100), topic or None, refresh))

    def _desk():
        from nseql.data.news import NewsDesk
        if "desk" not in news_desk:
            news_desk["desk"] = NewsDesk(st.exp_dir)
        return news_desk["desk"]

    from nseql.data.news_watch import NewsWatch
    watch = NewsWatch(st.exp_dir, _desk(), symbols=lambda: (_screening_open().reg.symbols if _screening_open() is not None else []),
                      scheduler=_screening_open, market_open=lambda: _calendar().is_open(datetime.now(views.IST).replace(tzinfo=None)))
    st.news_watch = watch

    @api.get("/news/recent")
    def news_recent(limit: int = 50, symbol: str = "", theme: str = ""):
        """Headlines recorded by the watcher, newest first, with the time this lab first saw each one."""
        return clean({"items": watch.recent(min(max(limit, 1), 300), symbol, theme), "status": watch.status()})

    @api.get("/news/watch")
    def news_watch_status():
        today = datetime.now(views.IST).strftime("%Y-%m-%d")
        return clean({**watch.status(), "today": watch.counts(f"{today}T00:00:00")})

    @api.get("/market/pulse")
    def market_pulse(limit: int = 30):
        return clean({"pulses": watch.pulses(min(max(limit, 1), 200)), "every_s": watch.pulse_every})

    @api.get("/screening/fills")
    def screening_fills(symbol: str = "", side: str = "", config_id: str = "", order_key: str = "", day: str = "", limit: int = 50, offset: int = 0):
        return clean(_need_screening().store.page("paper_fills", where={"symbol": symbol, "side": side, "config_id": config_id, "order_key": order_key},
                                                  order="ts DESC, fill_key", limit=min(max(limit, 1), 500), offset=max(offset, 0),
                                                  extra=_day("ts", day)))

    @api.get("/screening/positions")
    def screening_positions():
        """Open paper positions now: one row per configuration holding shares, marked at the last close."""
        sch = _need_screening()
        e, r, x = sch.engine, sch.reg, sch.engine.x
        from nseql.screening.registry import FAMILIES, TF_NAMES
        from nseql.screening.universe import _rule_name
        rows = []
        for i in np.flatnonzero(e.pos == 1):
            i = int(i)
            last = float(e.fe.last_close[r.sym[i]])
            q, entry = int(e.qty[i]), float(e.entry_px[i])
            ch = int(e.entry_ch[i]) / 100
            pnl = (last - entry) * q - ch
            rows.append({"config_id": str(r.ids[i]), "symbol": r.symbols[r.sym[i]], "rule": _rule_name(FAMILIES[r.fam[i]], r.params[i]),
                         "timeframe": TF_NAMES[r.tf[i]], "horizon": "intraday" if r.intraday[i] else "swing", "qty": q, "entry_price": round(entry, 2),
                         "last_price": round(last, 2), "stop_price": round(float(e.stop_px[i]), 2), "value_inr": round(last * q, 2),
                         "unrealised_inr": round(pnl, 2), "unrealised_pct": round((last / entry - 1) * 100, 3) if entry else None,
                         "exit_pending": bool(e.pend[i] < 0)})
        rows.sort(key=lambda z: -z["value_inr"])
        return clean({"rows": rows, "total_value_inr": round(sum(z["value_inr"] for z in rows), 2),
                      "total_unrealised_inr": round(sum(z["unrealised_inr"] for z in rows), 2), "working_orders": int((e.pend != 0).sum()),
                      "as_of": sch.watermark, "data_source": sch.provenance(),
                      "note": "simulated positions; unrealised P&L at the last 1-minute close, after entry charges, before exit charges"})

    _today_cache: dict = {}
    _session_cache: dict = {}

    def _session_cached(sch, db, d: str, live_from, today: str) -> dict:
        """Session decision counts: a past session never changes (cached for good); today's are refreshed every 60 s."""
        from nseql.screening.metrics import session_decisions
        key = (str(sch.root), d, live_from)
        hit = _session_cache.get(key)
        if hit and (d < today or time.time() - hit[0] < 60):
            return hit[1]
        v = session_decisions(db, d, live_from)
        _session_cache[key] = (time.time(), v)
        return v

    @api.get("/today")
    def today_view():
        """Cached for 10 s: Mission Control, My Trading and a phone may all poll it; the ledger changes once a minute."""
        sch = screening.get("sch")
        state = (id(sch), sch.watermark if sch is not None else None, st.kill.engaged, json.dumps(screening.get("live") or {}, default=str, sort_keys=True))
        hit = _today_cache.get("v")
        if hit and hit[1] == state and time.time() - hit[0] < 10:       # same minute, same kill switch and bot state
            return hit[2]
        v = _today_view()
        _today_cache["v"] = (time.time(), state, v)
        return v

    def _today_view():
        """Plain-language summary for the simple 'My trading' page: money, today's result, what is held, recent trades,
        whether the bot is working. Simulated (paper) trading only."""
        sch = _screening_open()
        ds = sch.provenance() if sch is not None else {"kind": "none", "label": "No market data attached", "live": False}
        mkt = views.market_session(_calendar())
        out = {"market": mkt, "data_source": ds, "kill_switch": st.kill.engaged, "live_trading": False, "started": sch is not None}
        if sch is None:
            live = screening.get("live") or {}
            out["bot"] = {"state": "error" if live.get("state") == "error" else "off", "message": live.get("error") or "The bot is not running yet."}
            return clean(out)
        from nseql.screening.metrics import _next_day
        x, db = sch.engine.x, sch.store.reader()          # read-only connection: never waits for, or blocks, the minute loop
        snap = x.snapshot()
        day = datetime.now(views.IST).strftime("%Y-%m-%d")
        day_start = db.execute("SELECT equity_inr FROM cycles WHERE minute < ? AND equity_inr IS NOT NULL ORDER BY minute DESC LIMIT 1", (day,)).fetchone()
        first_today = db.execute("SELECT equity_inr FROM cycles WHERE minute >= ? AND minute < ? AND equity_inr IS NOT NULL ORDER BY minute LIMIT 1", (day, _next_day(day))).fetchone()
        fills = [dict(r) for r in db.execute("SELECT o.symbol, o.side, o.qty, o.price, o.fill_ts, o.charges_paise, o.realized_paise, o.config_id, o.horizon "
                                             "FROM paper_orders o WHERE o.status IN ('filled','partial') ORDER BY o.fill_ts DESC LIMIT 25")]
        today_n = db.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN side='SELL' THEN realized_paise END),0), COALESCE(SUM(charges_paise),0), "
                             "COALESCE(SUM(side='BUY'),0), COALESCE(SUM(side='SELL'),0) "
                             "FROM paper_orders WHERE status IN ('filled','partial') AND fill_ts >= ? AND fill_ts < ?", (day, _next_day(day))).fetchone()
        last = db.execute("SELECT minute, evaluated, latency_ms FROM cycles WHERE status='processed' ORDER BY minute DESC LIMIT 1").fetchone()
        curve_day = db.execute("SELECT substr(MAX(minute),1,10) FROM cycles WHERE equity_inr IS NOT NULL").fetchone()[0]
        curve = db.execute("SELECT substr(minute,12,5), equity_inr FROM cycles WHERE minute >= ? AND minute < ? AND equity_inr IS NOT NULL ORDER BY minute",
                           (curve_day, _next_day(curve_day))).fetchall() if curve_day else []
        sells = db.execute("SELECT config_id, realized_paise, substr(fill_ts,12,2) FROM paper_orders WHERE side='SELL' AND status IN ('filled','partial') "
                           "AND fill_ts >= ? AND fill_ts < ?", (curve_day or day, _next_day(curve_day or day))).fetchall()
        hours = db.execute("SELECT substr(fill_ts,12,2), side, COUNT(*) FROM paper_orders WHERE status IN ('filled','partial') AND fill_ts >= ? AND fill_ts < ? "
                           "GROUP BY 1, 2", (curve_day or day, _next_day(curve_day or day))).fetchall()
        busy = db.execute("SELECT config_id, symbol, COUNT(*), COALESCE(SUM(CASE WHEN side='SELL' THEN realized_paise END),0) FROM paper_orders "
                          "WHERE status IN ('filled','partial') AND fill_ts >= ? AND fill_ts < ? GROUP BY 1, 2 ORDER BY 3 DESC, 4 LIMIT 5",
                          (curve_day or day, _next_day(curve_day or day))).fetchall()
        refused = db.execute("SELECT reason, SUM(n) FROM refusals WHERE minute >= ? AND minute < ? GROUP BY 1", (curve_day or day, _next_day(curve_day or day))).fetchall()
        from nseql.screening.registry import FAMILIES
        from nseql.screening.universe import _rule_name
        idx = {str(i): k for k, i in enumerate(sch.reg.ids)}
        def rule(cid):
            k = idx.get(cid)
            return _rule_name(FAMILIES[sch.reg.fam[k]], sch.reg.params[k]) if k is not None else "strategy"
        base = (day_start or first_today or [snap["equity_inr"]])[0]
        fam_pnl: dict[str, float] = {}
        wins = losses = 0
        for cid, rp, _h in sells:
            k = idx.get(cid)
            f = FAMILIES[sch.reg.fam[k]] if k is not None else "other"
            fam_pnl[f] = fam_pnl.get(f, 0.0) + (rp or 0) / 100
            wins += (rp or 0) > 0
            losses += (rp or 0) < 0
        per_hour: dict[str, dict] = {}
        for h, side, n in hours:
            per_hour.setdefault(h, {"hour": f"{h}:00", "buys": 0, "sells": 0})["buys" if side == "BUY" else "sells"] = n
        step = max(1, len(curve) // 120)
        holdings_rows = screening_positions()["rows"]
        alloc = {}
        for h in holdings_rows:
            alloc[h["symbol"]] = alloc.get(h["symbol"], 0.0) + h["value_inr"]
        charts = {"session": curve_day, "equity_curve": [{"t": t, "v": v} for t, v in curve[::step]] + ([{"t": curve[-1][0], "v": curve[-1][1]}] if curve and (len(curve) - 1) % step else []),
                  "day_open_value": base, "allocation": [{"label": k, "value": round(v, 2)} for k, v in sorted(alloc.items(), key=lambda z: -z[1])]
                  + [{"label": "Free cash", "value": round(snap["cash_inr"] - snap["reserved_inr"], 2)}],
                  "pnl_by_family": [{"label": k, "value": round(v, 2)} for k, v in sorted(fam_pnl.items(), key=lambda z: z[1])],
                  "wins": int(wins), "losses": int(losses), "trades_by_hour": [per_hour[h] for h in sorted(per_hour)]}
        LIMITS = (("cool-down", "cool-down after a sale"), ("daily cap", "daily cap reached"), ("one at a time", "already holding that stock"),
                  ("strategy type losing", "strategy type losing after costs"), ("daily loss limit", "today's loss limit"))
        limited = {label: int(sum(n for why, n in refused if str(why).startswith(key))) for key, label in LIMITS}
        charts["most_active"] = [{"strategy": rule(cid), "symbol": sym, "trades": int(n), "profit": rp / 100} for cid, sym, n, rp in busy]
        charts["limited"] = [{"label": k, "value": v} for k, v in limited.items() if v]
        charts["rules_version"] = (screening.get("meta") or {}).get("rules_version") or "1.0"
        from nseql.screening import rca as _rca
        try:
            rc = _rca.analyse(db, curve_day or day, write=False) if curve_day or day else []
            sm = _rca.summary(rc)
            charts["rca"] = {**sm, "latest": [{"time": str(t["exit_ts"])[11:16], "symbol": t["symbol"], "outcome": t["outcome"],
                                               "summary": t["summary"], "causes": t["causes"], "net_inr": round(t["net_inr"], 2)}
                                              for t in sorted(rc, key=lambda t: str(t["exit_ts"]), reverse=True)[:12]]}
        except Exception as e:      # noqa: BLE001 - shown, never breaks the page
            charts["rca"] = {"error": f"{type(e).__name__}: {e}"}
        from nseql.screening.metrics import account_figures, session_decisions
        meta_ = screening.get("meta") or {}
        fig = account_figures(sch, meta_, day)
        session = _session_cached(sch, db, curve_day or day, meta_.get("live_from"), day)
        age = None
        if last:
            age = (datetime.now(views.IST).replace(tzinfo=None) - pd.Timestamp(last[0]).to_pydatetime()).total_seconds()
        working = sch._thread is not None and sch._thread.is_alive()
        if st.kill.engaged:
            bot = {"state": "stopped", "message": "Paused by the kill switch: no new paper trades. Reset it on the Risk Control page."}
        elif not working:
            bot = {"state": "off", "message": "The bot is not running (replay finished or not started)."}
        elif not mkt["open"]:
            bot = {"state": "waiting", "message": f"Market {mkt['state']}. The bot starts checking again when the market opens."}
        elif age is not None and age > 180:
            bot = {"state": "stale", "message": f"No new prices for {int(age // 60)} minutes. Check that this laptop is online and awake."}
        else:
            bot = {"state": "ok", "message": f"Working: last candle {str(last[0])[11:16]} IST processed." if last else "Working: waiting for the first candle."}
        out.update({
            "bot": bot,
            "account": {"starting_capital": fig["starting_capital"], "value_now": fig["equity_now"], "cash_free": fig["cash_free"],
                        "invested": fig["invested"], "since_start": fig["pnl_since_start"], "return_since_start": fig["return_since_start"],
                        "exposure": fig["exposure"], "day_open_equity": fig["day_open_equity"],
                        "today": fig["pnl_today"], "today_trades": today_n[0], "today_buys": today_n[3], "today_sells": today_n[4], "today_realised": today_n[1] / 100,
                        "today_charges": today_n[2] / 100, "halted_today": snap["halted_today"], "windows": fig["windows"]},
            "session": session,
            "holdings": holdings_rows,
            "charts": charts,
            "recent_trades": [{"time": str(f["fill_ts"]).replace("T", " ")[:16], "action": "Bought" if f["side"] == "BUY" else "Sold", "symbol": f["symbol"],
                               "qty": f["qty"], "price": f["price"], "strategy": rule(f["config_id"]), "horizon": f["horizon"],
                               "profit": (f["realized_paise"] or 0) / 100 if f["side"] == "SELL" else None, "charges": (f["charges_paise"] or 0) / 100,
                               "config_id": f["config_id"]} for f in fills],
            "signals_today": {"accepted": session["accepted"], "eligible": session["eligible"], "warm_up": session["warm_up"],
                              "deferred": session["deferred"], "rejected": session["rejected"]},
        })
        return clean(out)

    def _radar_args():
        sch = _need_screening()
        now = datetime.now(views.IST).replace(tzinfo=None)
        return sch, screening.get("meta") or {}, screening_positions()["rows"], now, st.kill.engaged, bool(views.market_session(_calendar())["open"])

    _radar_cache: dict = {}

    @api.get("/radar")
    def radar_view():
        """Opportunity radar: every watchlist stock's decision state today, ranked by state then recorded expected edge
        (never by signal count), with portfolio gates, risk usage and feed coverage. Cached per processed minute."""
        from nseql.screening import radar as R
        a = _radar_args()
        key = (id(a[0]), a[0].watermark, a[4], a[5])
        hit = _radar_cache.get("v")
        if hit and hit[0] == key and time.time() - hit[1] < 30:
            return hit[2]
        v = clean({**R.radar(*a), "data_source": a[0].provenance()})
        _radar_cache["v"] = (key, time.time(), v)
        return v

    @api.get("/radar/{symbol}")
    def radar_dossier(symbol: str):
        """Decision dossier for one stock: gates, chart read at the last candle, today's signals with recorded reasons and
        expected edge, orders, and this account's past round trips in the stock."""
        from nseql.screening import radar as R
        sch, meta, pos, now, kill, mo = _radar_args()
        try:
            return clean(R.dossier(sch, meta, symbol.upper(), pos, now, kill, mo))
        except KeyError:
            raise HTTPException(404, f"{symbol} is not on the live watchlist") from None

    @api.get("/decisions")
    def decisions(limit: int = 40):
        """Decision stream: fills, refused buys with their recorded reasons, and portfolio events, newest first."""
        from nseql.screening import radar as R
        sch = _need_screening()
        return clean(R.stream(sch, screening.get("meta") or {}, min(max(limit, 1), 200)))

    class ApproveTrades(BaseModel):
        extra: int = Field(ge=1, le=20)
        reason: str = Field(min_length=20, max_length=1000)

    @api.post("/risk/extra-trades")
    def approve_trades(body: ApproveTrades, request: Request):
        """The operator allows `extra` more new trades today, beyond the daily limit, with a written reason. Operator key only
        (the read-only key is refused by auth); every approval is recorded and audited."""
        meta = screening.get("meta") or {}
        if not meta.get("account"):
            raise HTTPException(409, "no live paper account is running")
        day = datetime.now(views.IST).strftime("%Y-%m-%d")
        d = st.exp_dir / "approvals"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{day}.json"
        items = json.loads(f.read_text()) if f.exists() else []
        items.append({"account": meta["account"], "extra": body.extra, "reason": body.reason.strip(), "by": request.state.role,
                      "at": datetime.now(views.IST).replace(tzinfo=None).isoformat(timespec="seconds")})
        f.write_text(json.dumps(items, indent=2))
        st.registry.audit(request.state.role, "EXTRA_TRADES_APPROVED", account=meta["account"], day=day, extra=body.extra, reason=body.reason.strip())
        total = sum(a["extra"] for a in items if a["account"] == meta["account"])
        return {"day": day, "account": meta["account"], "approved_today": total, "approvals": [a for a in items if a["account"] == meta["account"]]}

    @api.get("/risk/extra-trades")
    def approvals(day: str = ""):
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        f = st.exp_dir / "approvals" / f"{d}.json"
        sch = screening.get("sch")
        snap = sch.engine.x.snapshot() if sch is not None else {}
        return {"day": d, "approvals": json.loads(f.read_text()) if f.exists() else [], "entries_today": snap.get("entries_today"),
                "entries_allowed_today": snap.get("entries_allowed_today")}

    @api.get("/screening/bars")
    def screening_bars(symbol: str, day: str = "", tf: int = 1):
        """A day's candles for one stock from the live account's stored bars: 1-minute, or completed 5/15-minute candles with
        the candle pattern as of each candle. Read-only."""
        from nseql.screening.price_action import bars as _bars
        if tf not in (1, 5, 15):
            raise HTTPException(400, "tf must be 1, 5 or 15")
        sch = _need_screening()
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        return clean({"symbol": symbol.upper(), "day": d, "tf": tf, "candles": _bars(sch.store.reader(), symbol.upper(), d, tf)})

    @api.get("/screening/chart")
    def screening_chart(symbol: str, day: str = "", at: str = ""):
        """Chart Analyst for one stock: 5-minute candles with EMA20/50, VWAP and RSI series, support and resistance levels, trend
        on 5m/15m/daily, patterns, a plain read, and the account's own buys and sells that day. `at` (HH:MM) reads the
        chart as it stood at that time (completed candles before it only). Read-only."""
        from nseql.screening.chart_analysis import analyse
        from nseql.screening.metrics import _next_day
        sch = _need_screening()
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        sym = symbol.upper()
        if sym not in sch.reg.symbols:
            raise HTTPException(404, f"{sym} is not on the watchlist")
        as_of = pd.Timestamp(f"{d}T{at}:00") if at else min(pd.Timestamp(_next_day(d)), pd.Timestamp(datetime.now(views.IST).replace(tzinfo=None)) + pd.Timedelta(minutes=1))
        db = sch.store.reader()
        a = analyse(db, sym, as_of, series=True)
        fills = db.execute("SELECT side, ts, qty, price, realized_paise FROM paper_fills WHERE symbol=? AND ts >= ? AND ts < ? ORDER BY ts",
                           (sym, d, _next_day(d))).fetchall()
        a["trades"] = [{"side": f[0], "t": str(f[1])[11:16], "qty": f[2], "price": f[3], "profit": (f[4] or 0) / 100 if f[0] == "SELL" else None} for f in fills]
        a["watchlist"] = list(sch.reg.symbols)
        return clean(a)

    @api.get("/structure")
    def structure_view(symbol: str, day: str = "", at: str = "", tf: int = 5):
        """Market structure for one stock as it stood at `at` (completed candles only): BOS/CHoCH/MSS, fair value gaps,
        order/breaker/mitigation blocks, liquidity levels and sweeps, premium/discount, OTE, opening range, VWAP, value
        area, with each concept's latest research verdict. Patterns are inferences from candles; order flow is not available."""
        from nseql.screening import concept_study as CS, market_structure as M
        from nseql.screening.metrics import _next_day
        if tf not in (5, 15):
            raise HTTPException(400, "tf must be 5 or 15")
        sch = _need_screening()
        sym = symbol.upper()
        if sym not in sch.reg.symbols:
            raise HTTPException(404, f"{sym} is not on the watchlist")
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        as_of = pd.Timestamp(f"{d}T{at}:00") if at else min(pd.Timestamp(_next_day(d)), pd.Timestamp(datetime.now(views.IST).replace(tzinfo=None)))
        out = M.annotate(sch.store.reader(), sym, as_of, tf)
        lat = CS.latest(st.exp_dir)
        verdicts = {}
        for r in lat.get("results", []):
            if r["horizon"] == CS.HORIZONS[0]:
                verdicts.setdefault(r["concept"], []).append({"source": r["source"], "verdict": r["verdict"], "n": r["n"], "mean_net": r["mean_net"]})
        out["verdicts"] = verdicts
        out["study_run"] = lat.get("run")
        return clean(out)

    # ------------------------------------------------------------------ historical validation (history_validation.py)
    def _history_job(force: bool = False) -> str:
        """Weekly, unattended, outside market hours: import Angel One 1-minute history and replay the live rules on it, in a
        separate low-priority process (never during a session; the live bot keeps the CPU)."""
        import subprocess
        import sys
        from nseql.screening import history_validation as H
        stt = H.status(st.exp_dir)
        if stt.get("state") in ("importing", "replaying", "studies") and _ig.get("history_proc") and _ig["history_proc"].poll() is None:
            return "running"
        last = stt.get("finished_at")
        if not force and last and (datetime.now() - datetime.fromisoformat(last)).days < 7:
            return "recent"
        if _review_busy():
            return "market hours"
        flags = 0x00004000 if os.name == "nt" else 0
        log = open(H.history_root(st.exp_dir) / "run.log", "w")
        _ig["history_proc"] = subprocess.Popen([sys.executable, "-m", "nseql.cli", "history-validate", "--months", "12"], stdout=log,
                                               stderr=subprocess.STDOUT, creationflags=flags,
                                               preexec_fn=(lambda: os.nice(10)) if os.name != "nt" else None)
        H._status(st.exp_dir, state="importing", phase="started", started_at=datetime.now().isoformat(timespec="seconds"))
        reg.audit("system", "HISTORY_VALIDATION_STARTED", forced=force)
        return "started"

    def _history_watch() -> None:
        import threading

        def loop():
            while True:
                time.sleep(1800)
                try:
                    if reviews.current is None and not reviews.pending:
                        _history_job()
                except Exception as e:      # noqa: BLE001
                    print(f"[history] {type(e).__name__}: {e}", flush=True)
        if not _ig.get("history_watch"):
            _ig["history_watch"] = threading.Thread(target=loop, name="history", daemon=True)
            _ig["history_watch"].start()

    @api.get("/history")
    def history_view():
        """Latest historical validation: protocol, segments (development, validation, holdout, contaminated), the live rules
        and the challenger against cash, NIFTY 50 and buy and hold, placebo and stress, concept and feature verdicts."""
        from nseql.screening import history_validation as H
        return clean(H.latest(st.exp_dir))

    @api.post("/history/run")
    def history_run():
        """Start a historical validation now (operator key only; refused during market hours)."""
        return {"result": _history_job(force=True)}

    @api.get("/integrity/anchors")
    def integrity_anchors():
        """Evidence-ledger head and its anchors outside the ledger, for an outside witness to record (read-only)."""
        from nseql.screening import integrity as I
        from nseql.screening.evidence_guard import verify_anchors
        L = I.Ledger(st.exp_dir)
        return clean({"head": L.verify(), **verify_anchors(st.exp_dir, L)})

    @api.get("/data/audit")
    def data_audit_view():
        """What the live Angel One feed actually delivered per session (first bar, bars per stock, late, re-sent, quarantined,
        arrival delay) and the historical minute dataset's coverage."""
        from nseql.screening import data_audit as DA
        return clean(DA.audit(st.exp_dir, st.data_dir))

    @api.get("/heatmaps")
    def heatmaps_catalog():
        """The sixteen heatmaps, each available / limited / unavailable (with the reason), plus the latest feature study."""
        from nseql.screening import feature_study as FS, heatmaps as HM
        meta = screening.get("meta") or {}
        return clean({"catalog": HM.catalog(), "timeframes": list(HM.TIMEFRAMES), "sectors": sorted(set(HM.SECTORS.values())),
                      "sector_of": HM.SECTORS, "account": meta.get("account"), "features": FS.latest(st.exp_dir)})

    @api.get("/heatmaps/{hid}")
    def heatmap(hid: str, tf: str = "1d", sector: str = "", at: str = ""):
        """One heatmap from stored data. `at` (YYYY-MM-DDTHH:MM) plays history back: only rows at or before it are used."""
        from nseql.screening import heatmaps as HM
        if hid not in {c[0] for c in HM.CATALOG}:
            raise HTTPException(404, f"no heatmap {hid}")
        if tf not in HM.TIMEFRAMES:
            raise HTTPException(400, f"tf must be one of {', '.join(HM.TIMEFRAMES)}")
        if at and not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", at):
            raise HTTPException(400, "at must be YYYY-MM-DDTHH:MM")
        meta = screening.get("meta") or {}
        root = Path(meta["root"]) if meta.get("root") else None
        sch = screening.get("sch")
        pos, eq = [], None
        if sch is not None and hid in ("portfolio_risk", "correlation"):
            pos = screening_positions()["rows"]
            eq = float(sch.engine.x.snapshot()["equity_inr"])
        items = watch.recent(300, "", "") if hid == "news" else None
        fa = (_fa_cache.get(next(iter(_fa_cache), None)) or (0, None))[1] if hid == "news" and _fa_cache else None
        h = HM.build(hid, root, st.exp_dir, as_of=f"{at}:00" if at else None, tf=tf, sectors=[sector] if sector else None,
                     positions=pos, equity=eq, news_items=items, fa=fa, live_from=meta.get("live_from"))
        if sch is not None:
            h["data_source"] = sch.provenance()
        h["generated_at"] = datetime.now(views.IST).replace(tzinfo=None).isoformat(timespec="seconds")
        return clean(h)

    @api.get("/research/features")
    def research_features():
        """Latest heatmap-feature study: information coefficients, incremental value over momentum, holdout, after costs."""
        from nseql.screening import feature_study as FS
        return clean(FS.latest(st.exp_dir))

    @api.get("/premarket")
    def premarket_view():
        """Pre-market shadow selection: today's list with its inputs and the forward evidence so far (read-only)."""
        from nseql.screening import premarket as PM
        return clean(PM.summary(st.exp_dir))

    @api.get("/rca/week")
    def rca_week(day: str = ""):
        """The week's RCA document (markdown) from the stored evening reviews; `day` = any day of that week."""
        from nseql.screening import rca_doc as rca
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        try:
            md, label = rca.weekly(st.exp_dir, d)
        except ValueError:
            raise HTTPException(422, "day must be YYYY-MM-DD")
        return {"week": label, "markdown": md}

    @api.get("/rca/{account}/{day}")
    def rca_day(account: str, day: str):
        """One session's RCA document (markdown), written by the evening review."""
        from nseql.screening import rca_doc as rca
        from nseql.screening.daily_review import review_dir
        if not account.replace("_", "").replace("-", "").isalnum():
            raise HTTPException(422, "bad account")
        f = review_dir(st.exp_dir, account, day) / "review.json"
        if not f.exists():
            raise HTTPException(404, "no review for that session yet")
        p = f.parent / "RCA.md"
        return {"account": account, "day": day, "markdown": p.read_text(encoding="utf-8") if p.exists() else rca.daily(json.loads(f.read_text()))}

    @api.get("/research/desk")
    def research_desk():
        """Head of Desk (read-only): its report, recent knowledge cards with provenance and research status, and the task
        queue. Started by the laptop's `research-desk` command outside market hours; nothing here trades."""
        from nseql.research.desk import report
        reg = st.registry
        cards = [{"id": c["id"], "research_status": c["research_status"], "mechanism": c["mechanism"], "duplicate_of": c.get("duplicate_of"),
                  "source": {k: c["card"]["source"].get(k) for k in ("provider", "kind", "url", "title", "published", "licence")},
                  "source_rule": c["card"].get("source_rule"), "interpretation": c["card"].get("interpretation"),
                  "interpreted": c["card"].get("interpreted"), "missing": c["card"].get("missing"),
                  "claimed_performance": c["card"].get("claimed_performance"), "evidence": c["card"].get("evidence"),
                  "synthetic_data": c["card"].get("synthetic_data")} for c in reg.cards(60)]
        return clean({"report": report(reg), "cards": cards,
                      "tasks": [{k: t[k] for k in ("id", "kind", "status", "attempts", "created_at", "finished_at")} | {"topic": t["payload"].get("topic")}
                                for t in reg.tasks(limit=500)][-40:]})

    @api.get("/research/concepts")
    def research_concepts():
        """Latest concept study: every market-structure concept against zero after costs, its simpler rule and random timing."""
        from nseql.screening import concept_study as CS
        return clean(CS.latest(st.exp_dir))

    @api.get("/benchmarks")
    def benchmarks_view():
        """The live account after costs next to cash, NIFTY 50, buy-and-hold of the watchlist and a simple trend rule."""
        from nseql.screening.benchmarks import compare
        meta = screening.get("meta") or {}
        if not meta.get("root"):
            raise HTTPException(404, "no live paper account yet")
        return clean(compare(Path(meta["root"]), st.data_dir))

    @api.get("/research/opportunities")
    def research_opportunities(day: str = ""):
        """The opportunity ledger of a reviewed day (taken, refused by reason, missed), from the research store. Hindsight, for
        research only; no trading decision reads it."""
        from nseql.screening.daily_review import live_accounts, review_dir
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        for acc in reversed(live_accounts(st.exp_dir)):
            f = review_dir(st.exp_dir, acc.name, d) / "opportunities.json"
            if f.exists():
                return clean(json.loads(f.read_text()))
        raise HTTPException(404, f"no reviewed opportunity ledger for {d} yet (written by the daily review after the close)")

    @api.get("/assistant/status")
    def assistant_status():
        """Everything the assistant needs to answer "how is it going?" in one read-only call: market, bot, account, positions,
        latest price of every watchlist stock, today's trades, feed freshness, the challenger and the latest evening review.
        Read-only; works with the viewer key."""
        from nseql.screening.metrics import _next_day
        now = datetime.now(views.IST).replace(tzinfo=None)
        day = now.strftime("%Y-%m-%d")
        t = today_view()
        out = {"asked_at": now.isoformat(timespec="seconds"), "market": t.get("market"), "bot": t.get("bot"), "kill_switch": t.get("kill_switch"),
               "live_trading": False, "account": t.get("account"), "positions": t.get("holdings"), "today_trades": t.get("recent_trades"),
               "signals_today": t.get("signals_today"), "data_source": t.get("data_source")}
        sch = screening.get("sch")
        if sch is not None:
            db = sch.store.reader()
            prices = []
            for sym in sch.reg.symbols:
                last = db.execute("SELECT ts, close FROM events WHERE symbol=? AND late=0 ORDER BY ts DESC LIMIT 1", (sym,)).fetchone()
                first = db.execute("SELECT open FROM events WHERE symbol=? AND ts >= ? AND ts < ? AND late=0 ORDER BY ts LIMIT 1",
                                   (sym, day, _next_day(day))).fetchone()
                prev = db.execute("SELECT close FROM events WHERE symbol=? AND ts < ? AND late=0 ORDER BY ts DESC LIMIT 1", (sym, day)).fetchone()
                if last:
                    prices.append({"symbol": sym, "price": last[1], "as_of": str(last[0]).replace("T", " ")[:16],
                                   "change_today": None if not prev or not prev[0] else round(last[1] / prev[0] - 1, 4),
                                   "from_open": None if not first or not first[0] else round(last[1] / first[0] - 1, 4)})
            out["prices"] = sorted(prices, key=lambda x: -(x["change_today"] or 0))
            modes = dict(db.execute("SELECT mode, COUNT(*) FROM cycles WHERE minute >= ? AND minute < ? AND status='processed' GROUP BY mode",
                                    (day, _next_day(day))).fetchall())
            recent = [{"minute": str(r[0])[11:16], "mode": r[1], "lag_s": None if r[2] is None else round(r[2]), "symbols": r[3]} for r in
                      db.execute("SELECT minute, mode, lag_s, symbols_with_data FROM cycles WHERE status='processed' ORDER BY minute DESC LIMIT 10")]
            out["feed"] = {"minutes_today_by_mode": modes, "recent": recent, "health": sch.feed_health(), "held": sch.held}
        ch = screening.get("challenger")
        if ch:
            c, cm = ch
            snap = c.engine.x.snapshot()
            out["challenger"] = {"account": c.root.name, "equity": snap["equity_inr"], "start_cash": cm.get("start_cash"),
                                 "contest_from": cm.get("contest_from"), "open_positions": snap["open_positions"]}
        from nseql.screening.daily_review import live_accounts, review_dir, status as _rstatus
        latest = None
        for acc in live_accounts(st.exp_dir):
            for d in sorted((st.exp_dir / "daily_review" / acc.name).glob("*/review.json"), reverse=True)[:1]:
                if latest is None or d.parent.name > latest[1]:
                    latest = (acc.name, d.parent.name)
        if latest:
            rv = json.loads((review_dir(st.exp_dir, *latest) / "review.json").read_text())
            out["latest_review"] = {"account": latest[0], "day": latest[1], "state": (_rstatus(st.exp_dir, *latest) or {}).get("state"),
                                    "headline": rv.get("headline"), "trade_report": rv.get("trade_report")}
        return clean(out)

    # ------------------------------------------------------------------ evidence integrity (adversarial layer; integrity.py)
    _ig: dict = {}

    def _integrity_report(max_age: float = 600) -> dict:
        from nseql.screening import integrity as I
        from nseql.screening.daily_review import _research_counts
        hit = _ig.get("rep")
        if hit and time.time() - hit[0] < max_age:
            return hit[1]
        rep = clean(I.report(st.exp_dir, st.data_dir, research=_research_counts(st.exp_dir)))
        _ig["rep"] = (time.time(), rep)
        return rep

    def _failure_inputs():
        from nseql.screening import rca_doc
        meta = screening.get("meta") or {}
        if not meta.get("root"):
            return None, None
        acc = Path(meta["root"])
        from nseql.screening import failure as F
        sess = F._sessions(acc) if (acc / "screening.sqlite").exists() else []
        dq = rca_doc.data_quality(acc, sess[-1], screening_only=True) if sess else None
        return acc, ({**dq, "day": sess[-1]} if dq else None)

    def _failure_enforce(rep: dict) -> list[str]:
        """Failure protocol (failure.py): frozen conditions at three levels. Strategy -> that family's new entries are refused;
        portfolio / system -> the kill switch (entries off, exits on). Only tightens; resuming is /failure/resume."""
        from nseql.screening import failure as F
        from nseql.screening import integrity as I
        from nseql.screening.evidence_guard import GuardedLedger
        acc, dq = _failure_inputs()
        sch = screening.get("sch")
        if acc is None or sch is None:
            return []
        fr = F.evaluate(acc, GuardedLedger(I.Ledger(st.exp_dir), "evaluation"), integrity_report=rep, data_quality=dq, apply=True)
        F.apply_to_executor(sch.engine.x, sch.reg, fr)
        out = []
        for lvl, target, cond in fr["new_suspensions"]:
            out.append(f"{lvl}:{target}:{cond}")
            st.notify("risk", f"Failure protocol: {lvl} suspension of {target} ({cond}). New entries stopped; exits continue.")
        if any(s_["level"] in ("portfolio", "system") for s_ in fr["suspended"]) and not st.kill.engaged:
            s_ = next(x for x in fr["suspended"] if x["level"] in ("portfolio", "system"))
            st.kill.engage(f"failure protocol {s_['level']} halt: {s_['condition']} ({s_['detail']})", datetime.now())
        return out

    _fx: dict = {}

    @api.get("/failure")
    def failure_report():
        """Failure intelligence: a dossier per methodology (five questions), the frozen conditions at three levels, open
        suspensions with their recovery checklist. Read-only (nothing is recorded by this request)."""
        from nseql.screening import failure as F
        from nseql.screening import integrity as I
        hit = _fx.get("v")
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        acc, dq = _failure_inputs()
        led = I.Ledger(st.exp_dir)
        if acc is None or not (acc / "screening.sqlite").exists():
            return {"started": False, "criteria": F.FAILURE_CRITERIA, "state": F.state(led)}
        rep = _integrity_report()
        fr = F.evaluate(acc, led, integrity_report=rep, data_quality=dq, apply=False)
        recon = I.cash_reconciliation(acc)
        revals = [{**e["body"], "at": e["at"]} for e in led.entries("failure_revalidation")]
        active = rep.get("suspension", {}).get("active", [])
        for s_ in fr["suspended"]:
            s_["recovery"] = F.recovery_check(s_["level"], s_["target"], suspended_at=s_["since"],
                                              data=F.recovery_data(dq, s_["since"]),
                                              reconciliation={"ok": bool(recon.get("ok")), "detail": f"cash differs from fills by Rs {recon.get('difference_inr')}"},
                                              revalidations=revals, integrity_active=active)
        out = clean({"started": True, "criteria": F.FAILURE_CRITERIA, "criteria_hash": F.criteria_hash(), **fr})
        _fx["v"] = (time.time(), out)
        return out

    class ResumeIn(BaseModel):
        level: str = Field(pattern="^(strategy|portfolio|system)$")
        target: str = Field(min_length=2, max_length=80)
        operator: str = Field(min_length=2, max_length=80)
        reason: str = Field(min_length=10, max_length=300)

    @api.post("/failure/resume")
    def failure_resume(body: ResumeIn):
        """Controlled recovery: every check must pass and an operator must give a reason. Never time-based."""
        from nseql.screening import failure as F
        from nseql.screening import integrity as I
        from nseql.screening.evidence_guard import GuardedLedger
        _fx.pop("v", None)
        rep = failure_report()
        sus = next((x for x in rep.get("suspended", []) if x["level"] == body.level and x["target"] == body.target), None)
        if sus is None:
            raise HTTPException(404, "no open suspension for that level and target")
        try:
            done = F.resume(GuardedLedger(I.Ledger(st.exp_dir), "operator"), body.level, body.target, operator=body.operator,
                            reason=body.reason, checks=sus["recovery"],
                            invalidated=body.target in {i["target"] for i in rep.get("invalidated", [])})
        except PermissionError as e:
            reg.audit(body.operator, "FAILURE_RESUME_DENIED", level=body.level, target=body.target, reason=str(e))
            raise HTTPException(403, str(e)) from None
        reg.audit(body.operator, "FAILURE_RESUMED", level=body.level, target=body.target, reason=body.reason)
        _fx.pop("v", None)
        sch = screening.get("sch")
        if sch is not None:
            F.apply_to_executor(sch.engine.x, sch.reg, F.state(I.Ledger(st.exp_dir)))
        return {"resumed": True, **done, "note": "for a portfolio or system halt, reset the kill switch as well (Risk page)"}

    def _integrity_enforce() -> list[str]:
        """Predeclared suspension rules (integrity.SUSPEND): engage the kill switch (reduce-only) for an unacknowledged
        trigger. Only tightens; only the operator can reset."""
        from nseql.screening import integrity as I
        rep = _integrity_report(max_age=0)
        fired = I.enforce(rep, st.kill, I.Ledger(st.exp_dir))
        try:
            fired += _failure_enforce(rep)
        except Exception as e:      # noqa: BLE001 - reported, never stops the lab
            print(f"[failure] check failed: {type(e).__name__}: {e}", flush=True)
        try:
            from nseql.screening.evidence_guard import anchor
            anchor(st.exp_dir, I.Ledger(st.exp_dir), audit=reg.audit, note="integrity check")
        except Exception as e:      # noqa: BLE001 - an anchor failure is reported, never stops the lab
            print(f"[integrity] anchor failed: {type(e).__name__}: {e}", flush=True)
        if fired:
            for s_ in st.sessions.values():
                s_.halt(st.kill.reason)
            reg.audit("system", "INTEGRITY_SUSPENSION", triggers=fired)
            st.notify("risk", f"Integrity suspension: {st.kill.reason}")
        return fired

    def _integrity_watch() -> None:
        """While live screening runs: re-check the suspension rules every 15 minutes (and right after each daily review)."""
        import threading

        def loop():
            while True:
                time.sleep(900)
                try:
                    _integrity_enforce()
                except Exception as e:      # noqa: BLE001 - reported, never stops the lab
                    print(f"[integrity] check failed: {type(e).__name__}: {e}", flush=True)
        if not _ig.get("watch"):
            _ig["watch"] = threading.Thread(target=loop, name="integrity", daemon=True)
            _ig["watch"].start()

    @api.get("/integrity")
    def integrity_view(refresh: bool = False):
        """Evidence Integrity: biases detected, contradicting evidence, failed hypotheses, validation, weaknesses,
        promotion eligibility and suspension rules. Read-only (viewer key works). Cached 10 minutes."""
        from nseql.screening import integrity as I
        rep = _integrity_report(max_age=0 if refresh else 600)
        return {**rep, "ledger_entries": [{k: e[k] for k in ("seq", "at", "kind", "subject", "body")} for e in I.Ledger(st.exp_dir).entries()][-60:]}

    @api.get("/brain")
    def brain_view(refresh: bool = False):
        """VEGA brain (observation only): uncertainty gates per entry, decision vs outcome vs execution, knowledge with its
        versions and corrections, shadow outcomes, strategy decay, shared risk, the brain's own measures and what is not built."""
        from nseql.screening import brain as B
        hit = _ig.get("brain")
        if hit and not refresh and time.time() - hit[0] < 600:
            return hit[1]
        out = clean(B.report(st.exp_dir, _integrity_report(max_age=0 if refresh else 600), st.data_dir))
        sch = screening.get("sch")
        if sch is not None:
            out["gates_now"] = clean(B.gates_now(sch, datetime.now(views.IST).replace(tzinfo=None)))
        _ig["brain"] = (time.time(), out)
        return out

    class IntegrityDecision(BaseModel):
        subject: str = Field(min_length=2, max_length=80)
        decision: str = Field(pattern="^(approve|reject)$")
        reason: str = Field(min_length=20, max_length=2000)
        candidate_fingerprint: str | None = Field(default=None, max_length=64)

    @api.post("/integrity/decision")
    def integrity_decision(body: IntegrityDecision, request: Request):
        """The operator's recorded decision on a promotion or a rules change (operator key only: the viewer key cannot write).
        Recording an approval changes no rule by itself: a rule change still ships as reviewed code."""
        from nseql.screening import integrity as I
        from nseql.screening.evidence_guard import GuardedLedger
        rec = {"decision": body.decision, "reason": body.reason.strip(), "by": request.state.role}
        if body.subject.startswith("challenger"):
            # bound to the exact candidate: the subject must name the current fingerprint, which is stored with the decision
            fp = (_integrity_report(max_age=0)["promotion"].get("candidate_fingerprint") or {})
            if not fp or body.subject != f"challenger {fp['fingerprint'][:16]}" or (body.candidate_fingerprint or fp["fingerprint"]) != fp["fingerprint"]:
                raise HTTPException(409, "an approval must name the current candidate fingerprint (see Evidence Integrity); "
                                         "the candidate may have changed")
            rec.update(candidate_fingerprint=fp["fingerprint"], candidate=fp["parts"])
        d = GuardedLedger(I.Ledger(st.exp_dir), "operator").append("decision", body.subject, rec)
        reg.audit(request.state.role, "INTEGRITY_DECISION", subject=body.subject, decision=body.decision, reason=body.reason, digest=d)
        _ig.pop("rep", None)
        return {"recorded": True, "digest": d}

    _fa_cache: dict = {}

    @api.get("/fundamental")
    def fundamental(symbol: str = ""):
        """Fundamental Analysis Agent: results, news tone, events, crowd emotion and behaviour for the live watchlist, as of now.
        Observation only. Cached for 5 minutes (daily inputs change slowly)."""
        from nseql.agents import fundamental as FA
        meta = screening.get("meta") or {}
        root = Path(meta["root"]) if meta.get("root") else None
        syms = [symbol.upper()] if symbol else list(meta.get("symbols") or [])
        if not syms:
            raise HTTPException(404, "no live watchlist yet: start live screening, or pass ?symbol=")
        key = (tuple(syms), str(root))
        hit = _fa_cache.get(key)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        now = datetime.now(views.IST).replace(tzinfo=None)
        d = FA.analyse(syms, pd.Timestamp(now), FA.default_sources(st.exp_dir, st.data_dir, root))
        snaps = st.exp_dir / "fundamental" / "snapshots.sqlite"
        if snaps.exists():
            with sqlite3.connect(f"file:{snaps}?mode=ro", uri=True) as db:
                d["snapshots"] = {"days": db.execute("SELECT COUNT(DISTINCT as_of) FROM snapshots").fetchone()[0],
                                  "first": db.execute("SELECT MIN(as_of) FROM snapshots").fetchone()[0]}
        out = clean(d)
        _fa_cache[key] = (time.time(), out)
        return out

    @api.get("/fundamental/test")
    def fundamental_test():
        """The agent's placebo test on the live account's round trips (see agents/fundamental.evaluate)."""
        from nseql.agents import fundamental as FA
        meta = screening.get("meta") or {}
        snaps = st.exp_dir / "fundamental" / "snapshots.sqlite"
        if not meta.get("root") or not snaps.exists():
            return {"verdict": "not enough evidence", "reason": "no agent snapshots yet: one is taken by the daily review after each close",
                    "min_trades": FA.MIN_TRADES, "min_days": FA.MIN_DAYS, "lenses": {}}
        return clean(FA.evaluate(Path(meta["root"]), snaps))

    @api.get("/review")
    def review_list():
        """Every closed session of the live paper accounts, with its daily-review state (latest first)."""
        from nseql.screening.daily_review import closed_sessions, live_accounts
        rows = []
        for acc in live_accounts(st.exp_dir):
            for day in closed_sessions(acc):
                rows.append({"account": acc.name, "day": day, "state": reviews.state(acc.name, day)})
        rows.sort(key=lambda r: (r["day"], r["account"]), reverse=True)
        return clean({"sessions": rows, "running": list(reviews.current) if reviews.current else None, "queued": [list(k) for k in reviews.pending],
                      "schedule": "after the 15:30 candle of each trading day, once the session is over (holidays have no session)"})

    @api.get("/review/{account}/{day}")
    def review_get(account: str, day: str):
        from nseql.screening.daily_review import review_dir, status as _status
        if "/" in account or "\\" in account or ".." in account or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise HTTPException(400, "bad account or day")
        f = review_dir(st.exp_dir, account, day) / "review.json"
        rev = json.loads(f.read_text()) if f.exists() else None
        return clean({"account": account, "day": day, "state": reviews.state(account, day), "status": _status(st.exp_dir, account, day), "review": rev})

    class ReviewRun(BaseModel):
        account: str
        day: str
        force: bool = False

    @api.post("/review/run")
    def review_run(body: ReviewRun):
        """Queue the review of one closed session (analysis only: it never trades or changes rules)."""
        from nseql.screening.daily_review import closed_sessions
        acc = st.exp_dir / "screening" / body.account
        if "/" in body.account or "\\" in body.account or ".." in body.account or not (acc / "live.json").exists():
            raise HTTPException(404, "unknown paper account")
        if body.day not in closed_sessions(acc):
            raise HTTPException(400, f"{body.account} has no closed session on {body.day}")
        r = reviews.submit(body.account, body.day, force=body.force)
        return {"account": body.account, "day": body.day, "result": r,
                "note": "waits until the market closes if a session is on" if _review_busy() else "starts now"}

    @api.get("/screening/rca")
    def screening_rca(day: str = ""):
        """Root cause for every completed round trip of a day (winners and losers). Documentation, not a trading input."""
        from nseql.screening import rca as _rca
        sch = _need_screening()
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        with sch.store._lock:
            rc = _rca.analyse(sch.store.db, d, write=False)
        return clean({"day": d, **_rca.summary(rc), "trades": rc,
                      "note": "'recovered after the sale' uses prices after the exit (hindsight): documentation only."})

    @api.get("/contest")
    def contest_view():
        """Incumbent vs challenger: the forward paper contest (if the challenger runs) and the latest replay contests.
        Synthetic, historical replay and forward results are labelled separately; only forward results can decide."""
        from nseql.screening.contest import forward_report
        out: dict = {"forward": None, "replays": []}
        _screening_open()
        if screening.get("challenger") and screening.get("sch") is not None:
            ch, cm = screening["challenger"]
            try:
                out["forward"] = forward_report(screening["sch"], ch, cm)
            except Exception as e:      # noqa: BLE001 - shown, never breaks the page
                out["forward"] = {"error": f"{type(e).__name__}: {e}"}
        base = st.exp_dir / "contest"
        if base.exists():
            reps = sorted(base.glob("*/report.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for p in reps[:5]:
                try:
                    out["replays"].append({"folder": p.parent.name, **json.loads(p.read_text())})
                except (OSError, ValueError):
                    continue
        rb = st.exp_dir / "robustness"
        out["robustness"] = None
        if rb.exists():
            reps = sorted(rb.glob("*/report.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if reps:
                try:
                    r = json.loads(reps[0].read_text())
                    out["robustness"] = {"folder": reps[0].parent.name, **{k: r[k] for k in ("kind", "kind_label", "sessions", "symbols", "challenger",
                                                                                            "monte_carlo", "walk_forward", "sensitivity") if k in r}}
                except (OSError, ValueError):
                    pass
        out["how"] = ("python -m nseql.cli contest --fixture  (synthetic, from a clean checkout); --dataset <id> for a historical replay; "
                      "python -m nseql.cli robustness --fixture for the robustness checks")
        return clean(out)

    @api.get("/screening/portfolio")
    def screening_portfolio():
        sch = _need_screening()
        db = sch.store.db
        with sch.store._lock:
            refused = dict(db.execute("SELECT reason, SUM(n) FROM refusals GROUP BY reason ORDER BY 2 DESC").fetchall())
            events = [json.loads(r[0]) for r in db.execute("SELECT detail FROM portfolio_events ORDER BY ts DESC LIMIT 50")]
            curve = [{"minute": r[0], "equity_inr": r[1], "cash_inr": r[2]} for r in
                     db.execute("SELECT minute, equity_inr, cash_inr FROM cycles WHERE equity_inr IS NOT NULL AND substr(minute, 12) = '15:30:00' ORDER BY minute")]
        return clean({**sch.engine.x.snapshot(), "refused_signals": refused, "events": events, "daily_close_equity": curve,
                      "note": "One shared simulated capital pot for every configuration. Signals the portfolio refused are counted "
                              "by reason; they remain in the decisions list as what the strategy wanted."})

    @api.get("/screening/cycles")
    def screening_cycles(status: str = "", limit: int = 100, offset: int = 0):
        return _page("cycles", "minute DESC", {"status": status}, limit, offset)

    class ProposeIn(BaseModel):
        changes: dict | None = None        # None = let the meta-optimiser propose a variation
        rationale: str = ""

    @api.post("/brain/versions/propose")
    def brain_propose(body: ProposeIn):
        out = brain.propose(body.changes, body.rationale)
        reg.audit("user", "BRAIN_VERSION_PROPOSED", **{k: v for k, v in out.items() if k != "changes"}, changes=out["changes"])
        return out

    class FrozenIn(BaseModel):
        dataset_id: str = FIXTURE_ID

    @api.post("/brain/versions/{vid}/frozen-benchmark")
    def brain_frozen(vid: str, body: FrozenIn):
        st.dataset(body.dataset_id)
        return st.job("brain_frozen_benchmark", lambda job: brain.frozen_benchmark(vid, body.dataset_id), version=vid)

    class ApproveIn(BaseModel):
        approver: str = Field(min_length=2, max_length=80)
        reason: str = Field(min_length=5, max_length=500)

    @api.post("/brain/versions/{vid}/promote")      # human-only promotion of a RESEARCH policy; unrelated to live trading
    def brain_approve(vid: str, body: ApproveIn):
        from nseql.brain.versions import LifecycleError
        try:
            out = brain.approve(vid, body.approver, body.reason)
        except PermissionError as e:
            reg.audit(body.approver, "BRAIN_APPROVAL_DENIED", version=vid, reason=str(e))
            raise HTTPException(403, str(e)) from None
        except LifecycleError as e:
            raise HTTPException(409, str(e)) from None
        reg.audit(body.approver, "BRAIN_VERSION_PROMOTED", version=vid, reason=body.reason)
        return out

    # ------------------------------------------------------------------ brokers, risk, notifications
    @api.get("/brokers")
    def brokers():
        kite = ZerodhaKite(st.gate)
        return {"live_trading_enabled": st.settings.live_trading_enabled,
                "adapters": [{**kite.describe(), "credentials_present": kite.connected}, Upstox(st.gate).describe(), AngelOneSmartAPI(st.gate).describe()],
                "market_data": [{"name": "replay (stored dataset)", "status": "IMPLEMENTED"},
                                {"name": "Kite historical REST", "status": "UNVERIFIED", "credentials_present": st.settings.kite_credentials_present},
                                {"name": "Angel One SmartAPI historical REST", "status": "UNVERIFIED"},
                                {"name": "Angel One 1-minute polling (screening loop)", "status": "UNVERIFIED"},
                                {"name": "TradingView chart exports (manual files)", "status": "IMPLEMENTED"},
                                {"name": "KiteTicker WebSocket", "status": "NOT IMPLEMENTED"},
                                {"name": "Angel One SmartStream WebSocket", "status": "NOT IMPLEMENTED"}],
                "gate_default": st.gate.check(None).to_dict(),
                "note": "order routing and market data are separate adapters; no order can be sent while the gate is closed"}

    @api.get("/execution/gate")
    def gate(sha256: str | None = None):
        return {"decision": st.gate.check(sha256).to_dict(), "approval_on_file": bool(sha256 and st.gate.approval(sha256)),
                "compliance": st.gate.compliance(),
                "how_to_approve": "a human runs scripts/approve_strategy.py in a terminal that holds HUMAN_APPROVAL_SECRET; there is no API for it"}

    @api.get("/risk")
    def risk():
        return clean({"kill_switch": {"engaged": st.kill.engaged, "reason": st.kill.reason, "history": st.kill.history},
                      "limits": RiskLimits().to_dict(), "live_trading_enabled": st.settings.live_trading_enabled,
                      "gate": st.gate.check(None).to_dict(),
                      "sessions": [{"session_id": k, "halted": s.halted_reason, "equity": s.state()["equity"], "capital": s.capital,
                                    "positions": len(s.state()["positions"]), "open_orders": len(s.state()["open_orders"])}
                                   for k, s in st.sessions.items()]})

    class KillIn(BaseModel):
        reason: str = Field(min_length=3, max_length=300)
        operator: str = Field(min_length=2, max_length=80)

    @api.post("/risk/kill")
    def kill(body: KillIn):
        st.kill.engage(f"manual: {body.reason} (by {body.operator})", datetime.now())
        for s in st.sessions.values():
            s.halt(st.kill.reason)
        reg.audit(body.operator, "KILL_SWITCH_ENGAGED", reason=body.reason)
        st.notify("kill_switch", f"Kill switch ENGAGED by {body.operator}: {body.reason}")
        return {"engaged": True, "reason": st.kill.reason}

    @api.post("/risk/reset")
    def reset(body: KillIn):
        try:
            from nseql.screening import failure as F
            from nseql.screening import integrity as I
            open_ = [x for x in F.state(I.Ledger(st.exp_dir))["suspended"] if x["level"] in ("portfolio", "system")]
        except Exception as exc:
            reg.audit(body.operator, "KILL_SWITCH_RESET_DENIED", reason="failure ledger unavailable")
            raise HTTPException(503, "Cannot verify active suspensions. Check the failure ledger before resetting.") from exc
        if open_:
            reg.audit(body.operator, "KILL_SWITCH_RESET_DENIED", reason="open failure-protocol halt")
            raise HTTPException(403, f"open {open_[0]['level']} halt ({open_[0]['condition']}): complete the recovery protocol "
                                     "(/failure/resume) first; a halt never ends because time passed")
        try:
            st.kill.reset(body.operator, body.reason, datetime.now())
        except PermissionError as e:
            reg.audit(body.operator, "KILL_SWITCH_RESET_DENIED", reason=str(e))
            raise HTTPException(403, str(e)) from None
        reg.audit(body.operator, "KILL_SWITCH_RESET", reason=body.reason)
        try:                                           # current integrity triggers are acknowledged; a new one engages again
            from nseql.screening import integrity as I
            from nseql.screening.evidence_guard import GuardedLedger
            ack = I.acknowledge(GuardedLedger(I.Ledger(st.exp_dir), "operator"), _integrity_report(max_age=0), body.operator, body.reason)
            if ack:
                reg.audit(body.operator, "INTEGRITY_ACKNOWLEDGED", triggers=ack)
        except Exception as e:      # noqa: BLE001 - the reset itself has happened
            print(f"[integrity] acknowledge failed: {type(e).__name__}: {e}", flush=True)
        return {"engaged": False, "note": "halted paper sessions stay halted; start a new session"}

    @api.get("/notifications")
    def notifications():
        return st.notifier.status()

    @api.post("/notifications/test")
    def notifications_test():
        ok = st.notifier.send("test", "NSE AI Quant Lab test notification")
        return {"delivered": ok, **st.notifier.status()}

    scheduler = PaperScheduler(lambda: st.sessions, notify=st.notify, lock=st.lock, meta=lambda sid: st.session_meta.get(sid, {}),
                               calendar=_calendar())
    app.state.scheduler = scheduler
    _restore_sessions()
    if os.environ.get("NSEQL_LIVE_SCREENING", "").lower() == "angelone":
        screening["live"] = {"state": "starting", "broker": "angelone"}     # before any request can reopen the account read-only
        threading.Thread(target=_start_live_screening, name="live-screening-bootstrap", daemon=True).start()
    def _premarket_loop():
        """Pre-market shadow selection: once per trading day between 09:00 and 09:14 IST, from data known at the previous
        close. A shadow only: the live bot's trading is unchanged (premarket.py is never imported by trading code)."""
        from nseql.screening import integrity as I
        from nseql.screening import premarket as PM
        from nseql.screening.evidence_guard import GuardedLedger
        while True:
            try:
                now = datetime.now(views.IST).replace(tzinfo=None)
                day = now.strftime("%Y-%m-%d")
                meta = screening.get("meta") or {}
                if (meta.get("mode") == "live" and _calendar().is_session(now.date()) and "09:00" <= now.strftime("%H:%M") < PM.OPEN_HHMM
                        and not (PM.store_dir(st.exp_dir) / f"{day}.json").exists()):
                    syms = [s for s in meta.get("symbols", []) if not s.replace(" ", "").upper().startswith("NIFTY")]
                    rec = PM.select(st.exp_dir, st.data_dir, Path(meta["root"]), syms, day, now=now,
                                    ledger=GuardedLedger(I.Ledger(st.exp_dir), "research"))
                    print(f"[premarket] {day}: shadow selection {', '.join(rec['selected'])}", flush=True)
            except Exception as e:                  # noqa: BLE001 - a shadow must never disturb the lab
                print(f"[premarket] error: {type(e).__name__}: {e}", flush=True)
            time.sleep(30)

    def _alert_view(now: datetime | None = None) -> dict | None:
        """Read-only view of the live paper account for Telegram alerts (store reader connection: never blocks trading)."""
        from nseql.screening import daily_review as DR
        from nseql.screening import premarket as PM
        from nseql.screening.metrics import _next_day
        from nseql.screening.registry import FAMILIES
        from nseql.screening.universe import _rule_name
        sch = _screening_open()
        if sch is None:
            return None
        now = now or datetime.now(views.IST).replace(tzinfo=None)
        day = now.strftime("%Y-%m-%d")
        db, snap = sch.store.reader(), sch.engine.x.snapshot()
        idx = {str(i): k for k, i in enumerate(sch.reg.ids)}
        def rule(cid):
            k = idx.get(cid)
            return _rule_name(FAMILIES[sch.reg.fam[k]], sch.reg.params[k]) if k is not None else None
        rows = db.execute("SELECT fill_key, ts, config_id, symbol, side, qty, price, charges_paise, realized_paise FROM paper_fills "
                          "WHERE ts >= ? AND ts < ? ORDER BY ts", (day, _next_day(day))).fetchall()
        fills = [{"key": r["fill_key"], "ts": r["ts"], "symbol": r["symbol"], "side": r["side"], "qty": r["qty"], "price": r["price"],
                  "charges_inr": (r["charges_paise"] or 0) / 100, "strategy": rule(r["config_id"]),
                  "realized_inr": None if r["realized_paise"] is None else r["realized_paise"] / 100} for r in rows]
        last = db.execute("SELECT MAX(minute) FROM cycles WHERE status='processed'").fetchone()[0]
        from nseql.screening.metrics import account_figures
        fig = account_figures(sch, screening.get("meta") or {}, day)
        sells = [f for f in fills if f["side"] == "SELL"]
        summary = {"equity": fig["equity_now"], "pnl_today": fig["pnl_today"], "since_start": fig["equity_now"] - fig["starting_capital"],
                   "buys": sum(f["side"] == "BUY" for f in fills), "sells": len(sells),
                   "realised": sum(f["realized_inr"] or 0 for f in sells), "charges": sum(f["charges_inr"] for f in fills),
                   "open_positions": snap["open_positions"]}
        pm_file = PM.store_dir(st.exp_dir) / f"{day}.json"
        pm = json.loads(pm_file.read_text(encoding="utf-8")) if pm_file.exists() else None
        rca = None
        root = (screening.get("meta") or {}).get("root")
        if root:
            f = DR.review_dir(st.exp_dir, Path(root).name, day) / "RCA.md"
            if f.exists():
                rca = alerts_mod.rca_excerpt(f.read_text(encoding="utf-8"))
        held = sorted({sch.reg.symbols[sch.reg.sym[i]] for i in np.flatnonzero(sch.engine.pos == 1)})
        last_good = dict(db.execute("SELECT symbol, MAX(ts) FROM events WHERE ts >= ? AND ts < ? GROUP BY symbol", (day, _next_day(day))).fetchall())
        waiting = {r[0]: r[1] for r in db.execute("SELECT symbol, MIN(decided_at) FROM paper_orders WHERE side='SELL' AND status = 'pending' "
                                                  "AND decided_at >= ? GROUP BY symbol",
                                                  (day,)).fetchall()}
        unresolved = [{"symbol": s_, "last_good": last_good.get(s_), "exit_waiting_since": waiting.get(s_)} for s_ in held]
        return {"day": day, "now": now.isoformat(timespec="seconds"), "market_open": views.market_session(_calendar(), now).get("open", False),
                "unresolved": unresolved,
                "fills": fills, "entries_today": snap.get("entries_today"), "entries_allowed": snap.get("entries_allowed_today"),
                "halted_today": bool(snap.get("halted_today")), "kill_switch": st.kill.engaged,
                "last_processed": last, "premarket": pm, "summary": summary, "rca": rca}

    def _alert_loop():
        """Telegram alerts: every 30 s, send what is new. Outbound only; never changes anything in the lab."""
        store = alerts_mod.AlertState(st.exp_dir / "alerts_state.json")
        cats = alerts_mod.categories(os.environ.get("TELEGRAM_ALERTS"))
        tg = st.notifier.channels["telegram"]
        def send(event, text):
            ok = tg.send(event, text)
            st.registry.audit("notifier", "NOTIFICATION", event=event, text=text[:300], delivered=ok, channel="telegram")
            return ok
        while True:
            try:
                v = _alert_view()
                if v is not None:
                    alerts_mod.step(v, store, send, cats)
            except Exception as e:                  # noqa: BLE001 - alerts must never disturb the lab
                print(f"[alerts] error: {type(e).__name__}: {e}", flush=True)
            time.sleep(30)

    def _reconcile_loop():
        """After each close (15:45+): compare the day's accepted 1-minute candles with Angel One's daily candle and record
        every disagreement. Same provider, different endpoint: labelled NOT independent. Nothing is changed."""
        from nseql.screening import reconcile as RC
        while True:
            try:
                now = datetime.now(views.IST).replace(tzinfo=None)
                day = now.strftime("%Y-%m-%d")
                out = st.exp_dir / "reconcile" / f"{day}.json"
                sch = _screening_open()
                if (sch is not None and _calendar().is_session(now.date()) and now.strftime("%H:%M") >= "15:45" and not out.exists()
                        and hasattr(sch.feed, "tokens")):
                    ref, failed = RC.angel_daily_reference(_angel_api(), sch.feed.tokens, day)
                    res = RC.reconcile_day(sch.store, day, ref, source="Angel One daily candle (same provider)", independent=False)
                    res["failed"] = failed
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(json.dumps(res, indent=1), encoding="utf-8")
                    print(f"[reconcile] {day}: {res['discrepancies']} discrepancies in {res['symbols_with_discrepancies']} symbols", flush=True)
            except Exception as e:                  # noqa: BLE001 - a check must never disturb the lab
                print(f"[reconcile] error: {type(e).__name__}: {e}", flush=True)
            time.sleep(120)

    if os.environ.get("NSEQL_LIVE_SCREENING", "").lower() == "angelone":
        threading.Thread(target=_reconcile_loop, name="reconcile", daemon=True).start()

    def _evidence():
        from nseql.data import connectors as C
        from nseql.data.evidence import EvidenceStore
        if "evidence" not in screening:
            ev = EvidenceStore(st.data_dir / "evidence.sqlite")
            C.register_all(ev)
            screening["evidence"] = ev
        return screening["evidence"]

    @api.get("/evidence/sources")
    def evidence_sources():
        """Data Observatory: every registered source with its authorization, licence, access route and ingestion health."""
        return clean({"sources": _evidence().health(),
                      "note": "Only operator-authorized sources are fetched (nseql evidence-authorize). Read-only view."})

    @api.get("/evidence/observations")
    def evidence_observations(entity: str, metric: str, as_of: str = "", research: bool = True, limit: int = 200):
        ts = as_of or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        return clean({"entity": entity, "metric": metric, "as_of": ts, "research_only": research,
                      "rows": _evidence().as_of(entity, metric, ts, research=research, limit=min(limit, 2000))})

    @api.get("/evidence/series")
    def evidence_series():
        rows = _evidence().db.execute("SELECT source_id, entity, metric, unit, COUNT(*), MIN(period_end), MAX(period_end), MAX(first_seen_at) "
                                      "FROM observations GROUP BY source_id, entity, metric ORDER BY source_id, entity").fetchall()
        return clean({"series": [dict(zip(("source", "entity", "metric", "unit", "observations", "from", "to", "last_seen"), r)) for r in rows]})

    @api.get("/evidence/lineage/{obs_id}")
    def evidence_lineage(obs_id: int):
        try:
            return clean(_evidence().lineage(obs_id))
        except Exception:
            raise HTTPException(404, "unknown observation")

    @api.get("/data/integrity")
    def data_integrity(day: str = ""):
        """Market-data integrity of the live account: quarantined candles by reason, discrepancies, raw provider answers."""
        sch = _screening_open()
        if sch is None:
            return {"started": False}
        db = sch.store.reader()
        d = day or datetime.now(views.IST).strftime("%Y-%m-%d")
        q = db.execute("SELECT reason, COUNT(*), MIN(ts), MAX(ts), COUNT(DISTINCT symbol) FROM event_quarantine WHERE ts >= ? AND ts < ? "
                       "GROUP BY reason ORDER BY COUNT(*) DESC", (d, d + "T99")).fetchall()
        try:
            disc = db.execute("SELECT symbol, field, ours, theirs, rel_diff, source, independent, note FROM discrepancies WHERE day = ? "
                              "ORDER BY ABS(rel_diff) DESC LIMIT 200", (d,)).fetchall()
            raw = db.execute("SELECT COUNT(*), SUM(status='error'), MAX(fetched_at) FROM raw_payloads WHERE fetched_at >= ?",
                             (datetime.fromisoformat(d).timestamp() - 19800,)).fetchone()
        except Exception:                           # an account opened before these tables existed (read-only connection)
            disc, raw = [], (0, 0, None)
        return clean({"started": True, "day": d,
                      "quarantine": [dict(zip(("reason", "candles", "first", "last", "symbols"), r)) for r in q],
                      "discrepancies": [dict(zip(("symbol", "field", "ours", "theirs", "rel_diff", "source", "independent", "note"), r)) for r in disc],
                      "raw_payloads": {"answers": raw[0] or 0, "refused": int(raw[1] or 0), "last": raw[2]}})

    def _evidence_loop():
        """Ingest authorized evidence sources once a day OUTSIDE market hours (07:00-08:30 IST), never during the session."""
        from nseql.data import connectors as C
        while True:
            try:
                now = datetime.now(views.IST).replace(tzinfo=None)
                mark = st.exp_dir / "evidence_sync" / f"{now:%Y-%m-%d}.json"
                if "07:00" <= now.strftime("%H:%M") < "08:30" and not mark.exists():
                    res = C.sync_authorized(_evidence())
                    mark.parent.mkdir(parents=True, exist_ok=True)
                    mark.write_text(json.dumps(res, indent=1), encoding="utf-8")
                    print(f"[evidence] {res}", flush=True)
            except Exception as e:                  # noqa: BLE001 - evidence ingestion never disturbs the lab
                print(f"[evidence] error: {type(e).__name__}: {e}", flush=True)
            time.sleep(300)

    if os.environ.get("NSEQL_LIVE_SCREENING", "").lower() == "angelone":
        threading.Thread(target=_evidence_loop, name="evidence", daemon=True).start()

    def _heartbeat_loop():
        """Every minute: write the time (and memory in use, when measurable) to experiments/logs/heartbeat.txt. When the
        lab stops without an error (2026-12-02/03), the watchdog logs this last heartbeat, so the time of death is known."""
        hb = st.exp_dir / "logs" / "heartbeat.txt"
        try:
            import psutil
            proc = psutil.Process()
        except Exception:                           # noqa: BLE001 - optional
            proc = None
        while True:
            try:
                hb.parent.mkdir(parents=True, exist_ok=True)
                mem = f", memory {proc.memory_info().rss / 2**20:.0f} MB" if proc else ""
                hb.write_text(f"{datetime.now():%Y-%m-%d %H:%M:%S}{mem}, threads {threading.active_count()}", encoding="utf-8")
            except Exception:                       # noqa: BLE001 - never disturbs the lab
                pass
            time.sleep(60)

    threading.Thread(target=_heartbeat_loop, name="heartbeat", daemon=True).start()
    app.state.alert_view = _alert_view
    if st.notifier.channels["telegram"].configured and os.environ.get("NSEQL_LIVE_SCREENING", "").lower() == "angelone":
        threading.Thread(target=_alert_loop, name="telegram-alerts", daemon=True).start()
    if os.environ.get("NSEQL_LIVE_SCREENING", "").lower() == "angelone":
        threading.Thread(target=_premarket_loop, name="premarket", daemon=True).start()
    if os.environ.get("NSEQL_NEWS_WATCH", "").lower() == "true" or (
            os.environ.get("NSEQL_LIVE_SCREENING", "").lower() == "angelone" and os.environ.get("NSEQL_NEWS_WATCH", "").lower() != "false"):
        st.news_watch.start()                       # news every 5 min, market pulse every 15 min while open
    if os.environ.get("NSEQL_SCHEDULER", "").lower() == "true":
        scheduler.start(float(os.environ.get("NSEQL_SCHEDULER_TICK_SECONDS", "60")))
    app.mount("/api", api)
    return app


def app_factory() -> FastAPI:
    return create_app()
