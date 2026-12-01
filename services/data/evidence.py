"""Point-in-time financial evidence warehouse: one store for every external observation, its raw source and its history.

The question it answers: "what information was actually available to VEGA at time T?"

  sources        the source registry: owner, documentation, access, licence, cost, rate limit, delay, whether the
                 operator AUTHORIZED automated access, plus the outcome of every ingestion run (health)
  raw_documents  each retrieved document exactly as received (append-only, SHA-256 fingerprint, size-bounded)
  observations   one row per (source, entity, metric, period) REVISION, never updated in place. A changed value
                 becomes a new revision pointing to the previous one; the old one stays.
  relationships  disclosure-derived links between companies; each needs an exact quote found in its source document
  run_log        every ingestion attempt, success or failure (nothing is reported as fetched unless it was)

Times kept for every observation:
  period_start/period_end   what the number is about (e.g. October CPI)
  published_at              when the source made it public (None when unknown -> not eligible for research)
  first_seen_at             when VEGA first stored it
  known_at                  when VEGA could have known it: the vintage date for a source that publishes vintages
                            (ALFRED-style real-time periods), otherwise first_seen_at
Research reads through `as_of(...)`, which only returns revisions with known_at <= T and a publication time.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

MAX_DOC_BYTES = 25_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (source_id TEXT PRIMARY KEY, name TEXT, owner TEXT, docs_url TEXT, access TEXT, auth TEXT,
  hosts TEXT, licence TEXT, cost TEXT, rate_limit TEXT, min_interval_s REAL, frequency TEXT, expected_delay TEXT, coverage TEXT,
  authorized INTEGER NOT NULL DEFAULT 0, fallback TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS run_log (source_id TEXT, started_at TEXT, finished_at TEXT, status TEXT, records INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS raw_documents (doc_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT, url TEXT, retrieved_at TEXT,
  content_type TEXT, bytes INTEGER, sha256 TEXT, content BLOB, UNIQUE (source_id, sha256));
CREATE TABLE IF NOT EXISTS observations (obs_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, entity TEXT NOT NULL,
  instrument TEXT, metric TEXT NOT NULL, value REAL, unit TEXT, currency TEXT, period_start TEXT, period_end TEXT NOT NULL,
  effective_date TEXT, published_at TEXT, first_seen_at TEXT NOT NULL, retrieved_at TEXT, known_at TEXT NOT NULL, source_url TEXT,
  doc_id INTEGER, revision INTEGER NOT NULL, prev_obs_id INTEGER, parse_method TEXT, quality TEXT, limitations TEXT, licence TEXT,
  expected_freshness TEXT);
CREATE INDEX IF NOT EXISTS ix_obs_key ON observations(entity, metric, period_end, source_id, revision);
CREATE INDEX IF NOT EXISTS ix_obs_known ON observations(known_at);
CREATE TABLE IF NOT EXISTS relationships (rel_id INTEGER PRIMARY KEY AUTOINCREMENT, company TEXT NOT NULL, counterparty TEXT,
  rel_type TEXT NOT NULL, period TEXT, published_at TEXT, first_seen_at TEXT, doc_id INTEGER NOT NULL, evidence_quote TEXT NOT NULL,
  amount REAL, currency TEXT, concentration_pct REAL, denominator TEXT, limitations TEXT, revision INTEGER NOT NULL, prev_rel_id INTEGER);
"""


class Unauthorized(PermissionError):
    pass


class EvidenceError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Source:
    source_id: str
    name: str
    owner: str
    docs_url: str
    access: str                       # "documented API", "official download", "manual import", ...
    hosts: list[str]                  # the only hosts automated access may contact
    licence: str
    cost: str = "free"
    auth: str = "none"
    rate_limit: str = "not documented"
    min_interval_s: float = 1.0
    frequency: str = ""
    expected_delay: str = ""
    coverage: str = ""
    authorized: bool = False          # set by the OPERATOR only; research code cannot change it
    fallback: str = "manual import"
    notes: str = ""


class EvidenceStore:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = Path(path)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ sources
    def register(self, s: Source) -> None:
        """Add or refresh a source's description. The `authorized` flag is NOT changed here once a source exists:
        only `authorize()` (an operator action) changes it."""
        with self._lock:
            old = self.db.execute("SELECT authorized FROM sources WHERE source_id = ?", (s.source_id,)).fetchone()
            auth = old[0] if old else int(s.authorized)
            self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (s.source_id, s.name, s.owner, s.docs_url, s.access, s.auth, json.dumps(s.hosts), s.licence, s.cost,
                             s.rate_limit, s.min_interval_s, s.frequency, s.expected_delay, s.coverage, auth, s.fallback, s.notes))

    def authorize(self, source_id: str, allowed: bool, *, operator: str) -> None:
        if not operator:
            raise Unauthorized("authorizing a source is an operator action")
        with self._lock:
            n = self.db.execute("UPDATE sources SET authorized = ? WHERE source_id = ?", (int(allowed), source_id)).rowcount
            if not n:
                raise EvidenceError(f"unknown source {source_id}")
            self.log(source_id, "authorized" if allowed else "deauthorized", 0, f"by {operator}")

    def source(self, source_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM sources WHERE source_id = ?", (source_id,)).fetchone()
        return {**dict(r), "hosts": json.loads(r["hosts"] or "[]"), "authorized": bool(r["authorized"])} if r else None

    def log(self, source_id: str, status: str, records: int, detail: str = "", started_at: str | None = None) -> None:
        self.db.execute("INSERT INTO run_log VALUES (?,?,?,?,?,?)", (source_id, started_at or _now(), _now(), status, records, detail[:500]))

    def health(self) -> list[dict]:
        """Per source: last attempt, last success, last failure reason, records, document and observation counts."""
        out = []
        for s in self.db.execute("SELECT * FROM sources ORDER BY source_id").fetchall():
            sid = s["source_id"]
            last = self.db.execute("SELECT * FROM run_log WHERE source_id = ? AND status NOT IN ('authorized','deauthorized') "
                                   "ORDER BY finished_at DESC LIMIT 1", (sid,)).fetchone()
            ok = self.db.execute("SELECT MAX(finished_at) FROM run_log WHERE source_id = ? AND status = 'ok'", (sid,)).fetchone()[0]
            fails = self.db.execute("SELECT COUNT(*) FROM run_log WHERE source_id = ? AND status NOT IN ('ok','authorized','deauthorized')",
                                    (sid,)).fetchone()[0]
            n_obs = self.db.execute("SELECT COUNT(*), MAX(first_seen_at), MIN(period_end), MAX(period_end) FROM observations "
                                    "WHERE source_id = ?", (sid,)).fetchone()
            out.append({**{k: s[k] for k in ("source_id", "name", "owner", "docs_url", "access", "auth", "licence", "cost", "rate_limit",
                                             "frequency", "expected_delay", "fallback", "notes")},
                        "hosts": json.loads(s["hosts"] or "[]"), "authorized": bool(s["authorized"]),
                        "last_attempt": dict(last) if last else None, "last_success": ok, "failures": fails,
                        "observations": n_obs[0], "last_new_observation": n_obs[1], "coverage_from": n_obs[2], "coverage_to": n_obs[3],
                        "documents": self.db.execute("SELECT COUNT(*) FROM raw_documents WHERE source_id = ?", (sid,)).fetchone()[0]})
        return out

    # ------------------------------------------------------------------ raw documents
    def add_document(self, source_id: str, url: str, content: bytes, content_type: str = "") -> int:
        """Store a retrieved document as received. The same bytes from the same source are stored once."""
        if len(content) > MAX_DOC_BYTES:
            raise EvidenceError(f"document larger than {MAX_DOC_BYTES} bytes refused")
        sha = hashlib.sha256(content).hexdigest()
        with self._lock:
            r = self.db.execute("SELECT doc_id FROM raw_documents WHERE source_id = ? AND sha256 = ?", (source_id, sha)).fetchone()
            if r:
                return r[0]
            return self.db.execute("INSERT INTO raw_documents (source_id, url, retrieved_at, content_type, bytes, sha256, content) "
                                   "VALUES (?,?,?,?,?,?,?)", (source_id, url, _now(), content_type, len(content), sha, content)).lastrowid

    def document(self, doc_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM raw_documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------------ observations
    def add_observation(self, *, source_id: str, entity: str, metric: str, value: float | None, period_end: str, doc_id: int,
                        unit: str = "", currency: str = "", period_start: str = "", instrument: str = "", effective_date: str = "",
                        published_at: str | None = None, vintage_at: str | None = None, parse_method: str = "", quality: str = "ok",
                        limitations: str = "", source_url: str = "", expected_freshness: str = "", seen_at: str | None = None) -> dict:
        """Append an observation. Same value as the latest revision -> nothing new. A different value -> a new revision.
        `vintage_at`: only for sources that publish real-time vintages (the moment that value became the official one)."""
        if doc_id is None or self.document(doc_id) is None:
            raise EvidenceError("every observation must link to a stored raw document")
        if value is not None and not isinstance(value, (int, float)):
            raise EvidenceError("value must be numeric or None (missing is None, never zero)")
        src = self.source(source_id)
        if src is None:
            raise EvidenceError(f"unknown source {source_id}")
        seen = seen_at or _now()
        known = vintage_at or seen
        with self._lock:
            prev = self.db.execute("SELECT obs_id, value, revision FROM observations WHERE source_id=? AND entity=? AND metric=? "
                                   "AND period_end=? ORDER BY revision DESC LIMIT 1", (source_id, entity, metric, period_end)).fetchone()
            if prev and ((prev["value"] is None and value is None) or (prev["value"] is not None and value is not None
                                                                         and abs(prev["value"] - value) <= 1e-12 * max(1, abs(value)))):
                return {"status": "unchanged", "obs_id": prev["obs_id"], "revision": prev["revision"]}
            rev = (prev["revision"] + 1) if prev else 1
            oid = self.db.execute(
                "INSERT INTO observations (source_id, entity, instrument, metric, value, unit, currency, period_start, period_end, "
                "effective_date, published_at, first_seen_at, retrieved_at, known_at, source_url, doc_id, revision, prev_obs_id, "
                "parse_method, quality, limitations, licence, expected_freshness) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, entity, instrument, metric, value, unit, currency, period_start, period_end, effective_date, published_at,
                 seen, seen, known, source_url, doc_id, rev, prev["obs_id"] if prev else None, parse_method, quality, limitations,
                 src["licence"], expected_freshness)).lastrowid
            return {"status": "revised" if prev else "new", "obs_id": oid, "revision": rev}

    def as_of(self, entity: str, metric: str, ts: str, *, research: bool = True, limit: int = 1000) -> list[dict]:
        """The latest revision of each period that VEGA could have known at `ts` (known_at <= ts). With research=True,
        observations without a publication time are excluded (their availability cannot be established)."""
        q = ("SELECT * FROM observations o WHERE entity=? AND metric=? AND known_at <= ?" + (" AND published_at IS NOT NULL AND published_at <= ?"
             if research else "") + " AND revision = (SELECT MAX(revision) FROM observations i WHERE i.source_id=o.source_id AND "
             "i.entity=o.entity AND i.metric=o.metric AND i.period_end=o.period_end AND i.known_at <= ?) ORDER BY period_end LIMIT ?")
        args = (entity, metric, ts, ts, ts, limit) if research else (entity, metric, ts, ts, limit)
        return [dict(r) for r in self.db.execute(q, args).fetchall()]

    def history(self, entity: str, metric: str, period_end: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM observations WHERE entity=? AND metric=? AND period_end=? "
                                                  "ORDER BY source_id, revision", (entity, metric, period_end)).fetchall()]

    def lineage(self, obs_id: int) -> dict:
        """An observation with its raw source document (fingerprint and URL) and previous revisions."""
        o = self.db.execute("SELECT * FROM observations WHERE obs_id = ?", (obs_id,)).fetchone()
        if not o:
            raise EvidenceError("unknown observation")
        d = self.db.execute("SELECT doc_id, url, retrieved_at, sha256, bytes FROM raw_documents WHERE doc_id = ?", (o["doc_id"],)).fetchone()
        chain, cur = [], o["prev_obs_id"]
        while cur:
            p = self.db.execute("SELECT obs_id, value, revision, known_at, prev_obs_id FROM observations WHERE obs_id = ?", (cur,)).fetchone()
            chain.append(dict(p))
            cur = p["prev_obs_id"]
        return {"observation": dict(o), "document": dict(d) if d else None, "previous_revisions": chain}

    # ------------------------------------------------------------------ relationships (disclosure-derived only)
    def add_relationship(self, *, company: str, rel_type: str, doc_id: int, evidence_quote: str, counterparty: str | None = None,
                         period: str = "", published_at: str | None = None, amount: float | None = None, currency: str = "",
                         concentration_pct: float | None = None, denominator: str = "", limitations: str = "") -> int:
        """A relationship is stored only with an exact quote that appears in its stored source document. A disclosure
        that names no counterparty stays anonymous (counterparty None): nothing is inferred."""
        doc = self.document(doc_id)
        if doc is None:
            raise EvidenceError("a relationship needs its source document")
        quote = " ".join((evidence_quote or "").split())
        text = " ".join(bytes(doc["content"]).decode("utf-8", "replace").split())
        if len(quote) < 20 or quote not in text:
            raise EvidenceError("the evidence quote must appear exactly in the source document (at least 20 characters)")
        if counterparty is not None and counterparty.strip().lower() not in quote.lower():
            raise EvidenceError("a named counterparty must be named in the quoted evidence")
        if concentration_pct is not None and not denominator:
            raise EvidenceError("a concentration percentage needs its denominator (e.g. 'consolidated revenue FY2025')")
        with self._lock:
            prev = self.db.execute("SELECT rel_id, revision FROM relationships WHERE company=? AND IFNULL(counterparty,'')=? AND rel_type=? "
                                   "AND period=? ORDER BY revision DESC LIMIT 1", (company, counterparty or "", rel_type, period)).fetchone()
            return self.db.execute("INSERT INTO relationships (company, counterparty, rel_type, period, published_at, first_seen_at, doc_id, "
                                   "evidence_quote, amount, currency, concentration_pct, denominator, limitations, revision, prev_rel_id) "
                                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (company, counterparty, rel_type, period, published_at, _now(), doc_id, quote, amount, currency,
                                    concentration_pct, denominator, limitations, (prev["revision"] + 1) if prev else 1,
                                    prev["rel_id"] if prev else None)).lastrowid

    def relationships(self, company: str | None = None) -> list[dict]:
        q = "SELECT * FROM relationships" + (" WHERE company = ? OR counterparty = ?" if company else "") + " ORDER BY company, rel_type"
        return [dict(r) for r in self.db.execute(q, (company, company) if company else ()).fetchall()]


def earnings_surprise(actual: dict, expectation: dict | None) -> dict:
    """A surprise exists only against an expectation that was KNOWN before the result was published, from a labelled
    source (authorized consensus, a frozen VEGA forecast or a documented model). Otherwise: no surprise is computed."""
    if expectation is None:
        return {"surprise": None, "reason": "no expectation recorded before the release"}
    if not actual.get("published_at"):
        return {"surprise": None, "reason": "the result has no publication time"}
    if not expectation.get("known_at") or expectation["known_at"] >= actual["published_at"]:
        return {"surprise": None, "reason": "the expectation was not known before the result was published"}
    if not expectation.get("expectation_source"):
        return {"surprise": None, "reason": "the expectation has no labelled source"}
    a, e = actual.get("value"), expectation.get("value")
    if a is None or e is None:
        return {"surprise": None, "reason": "actual or expected value missing"}
    return {"surprise": a - e, "surprise_pct": (a - e) / abs(e) if e else None, "expectation_source": expectation["expectation_source"],
            "expectation_known_at": expectation["known_at"], "published_at": actual["published_at"]}


class Fetcher:
    """The only way connectors reach the internet: the source must be AUTHORIZED by the operator, the URL's host must be
    one of the source's listed hosts, requests are spaced by the source's minimum interval, and failures (rate limits,
    outages) are logged as failures with no observations written."""

    def __init__(self, store: EvidenceStore, client=None, sleep=time.sleep, clock=time.monotonic, retries: int = 2):
        import httpx
        self.store, self.client = store, client or httpx.Client(timeout=30.0, follow_redirects=False,
                                                                 headers={"User-Agent": "nseql-evidence/1.0"})
        self.sleep, self.clock, self.retries, self._last = sleep, clock, retries, {}

    def get(self, source_id: str, url: str) -> tuple[int, bytes, str]:
        src = self.store.source(source_id)
        if src is None or not src["authorized"]:
            self.store.log(source_id, "blocked", 0, "source not authorized by the operator")
            raise Unauthorized(f"{source_id} is not authorized for automated access")
        host = urlparse(url).hostname or ""
        if urlparse(url).scheme != "https" or host not in src["hosts"]:
            self.store.log(source_id, "blocked", 0, f"host {host} is not a listed host of this source")
            raise Unauthorized(f"{host} is not a listed host of {source_id}")
        wait = (self._last.get(source_id, -1e9) + float(src["min_interval_s"] or 1.0)) - self.clock()
        if wait > 0:
            self.sleep(wait)
        detail = ""
        for attempt in range(self.retries + 1):
            self._last[source_id] = self.clock()
            try:
                r = self.client.get(url)
            except Exception as e:  # noqa: BLE001 - network failure: logged, retried, never invented
                detail = f"{type(e).__name__}"
                if attempt < self.retries:
                    self.sleep(min(30.0, 2.0 * 2 ** attempt))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                detail = f"HTTP {r.status_code}"
                if attempt < self.retries:
                    self.sleep(min(60.0, float(r.headers.get("retry-after") or 2.0 * 2 ** attempt)))
                continue
            if r.status_code >= 400:
                self.store.log(source_id, "error", 0, f"HTTP {r.status_code} for {url}")
                raise EvidenceError(f"HTTP {r.status_code}")
            return r.status_code, r.content, r.headers.get("content-type", "")
        self.store.log(source_id, "rate_limited" if "429" in detail else "unavailable", 0, f"{detail} after {self.retries + 1} attempts")
        raise EvidenceError(f"{source_id} unavailable: {detail}")
