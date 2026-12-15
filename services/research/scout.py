"""External research scout (phase "Autonomous edge discovery", 2026-11-29).

Finds published trading research on its own, records where it came from, and turns what the source actually states into
a research knowledge card. It never invents rules.

Sources (open, authorised, read-only metadata APIs; no scraping, no paywalled full text):
  arXiv      export.arxiv.org/api       q-fin categories (TR trading, ST statistical finance, PM portfolio management)
  OpenAlex   api.openalex.org/works     scholarly works with abstracts and licence metadata
Each source record keeps url, title, authors, publication date, retrieval time, venue, licence (as the API states it)
and the abstract.

Trust boundary:
  * Retrieved text is DATA. It is never executed, never passed to a model as instructions, and never reaches the
    strategy sandbox (generated code has no network). Text that tries to instruct ("ignore previous instructions",
    "system prompt", ...) is flagged and excluded from rule extraction.
  * Rule extraction is deterministic: a small library of rule patterns (moving-average crossover, time-series
    momentum, RSI thresholds, N-day breakout, cross-sectional reversal ...). A methodology is "complete" only when every
    number it needs is stated in the source; otherwise it is "incomplete" with the missing pieces named. VEGA's
    interpretation is recorded separately from the source sentence it came from.
  * Performance claims are recorded as claims, never as evidence.
"""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Callable

from nseql.contracts.spec import StrategySpec

ARXIV = "https://export.arxiv.org/api/query"
OPENALEX = "https://api.openalex.org/works"
USER_AGENT = "nseql-research-scout/1.0 (open research metadata; respects API rate limits)"
INJECTION = re.compile(r"ignore (all |any )?(previous|prior|above) instructions|system prompt|you are (now )?an? (ai|assistant)|"
                       r"disregard .{0,30}instructions|<\s*script|BEGIN (SYSTEM|PROMPT)", re.I)
MAX_TEXT = 6000

# research topics the desk can ask for (economically motivated, testable on daily NSE equity bars)
TOPICS = {
    "time_series_momentum": "time series momentum trading rule equity",
    "moving_average_rules": "moving average crossover trading rule profitability",
    "short_term_reversal": "short-term reversal stock returns",
    "rsi_rules": "relative strength index trading rule",
    "breakout_rules": "price breakout channel trading rule",
    "indian_market_anomalies": "Indian stock market anomaly NSE",
    "overnight_intraday": "overnight intraday return decomposition stocks",
    "volatility_timing": "volatility managed portfolio timing",
}


def clean_text(s: str | None) -> tuple[str, bool]:
    """Untrusted text -> plain bounded text, and whether it looks like an injection attempt."""
    if not s:
        return "", False
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", str(s))
    t = re.sub(r"<[^>]{0,200}>", " ", t)                      # markup is not content
    t = re.sub(r"\s+", " ", t).strip()[:MAX_TEXT]
    return t, bool(INJECTION.search(t))


def source_id(url: str) -> str:
    return "SRC-" + hashlib.sha256(url.encode()).hexdigest()[:12]


# ------------------------------------------------------------------ retrieval (an injectable `get` keeps tests offline)
def _http_get(url: str, params: dict) -> tuple[int, str]:
    import httpx
    r = httpx.get(url, params=params, headers={"User-Agent": USER_AGENT}, timeout=30.0, follow_redirects=True)
    return r.status_code, r.text


def search_arxiv(query: str, n: int = 10, get: Callable = _http_get) -> list[dict]:
    q = f"(cat:q-fin.TR OR cat:q-fin.ST OR cat:q-fin.PM) AND all:({query})"
    code, text = get(ARXIV, {"search_query": q, "start": 0, "max_results": n, "sortBy": "relevance"})
    if code != 200:
        raise RuntimeError(f"arXiv answered HTTP {code}")
    ns = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    out, now = [], datetime.now().isoformat(timespec="seconds")
    for e in ET.fromstring(text).findall("a:entry", ns):
        url = (e.findtext("a:id", "", ns) or "").strip()
        lic = next((l.get("href") for l in e.findall("a:link", ns) if l.get("rel") == "license"), None)
        abstract, flagged = clean_text(e.findtext("a:summary", "", ns))
        title, f2 = clean_text(e.findtext("a:title", "", ns))
        out.append({"id": source_id(url), "kind": "preprint", "provider": "arXiv", "url": url, "title": title,
                    "authors": [clean_text(a.findtext("a:name", "", ns))[0] for a in e.findall("a:author", ns)],
                    "published": (e.findtext("a:published", "", ns) or "")[:10], "retrieved_at": now, "venue": "arXiv",
                    "licence": lic or "arXiv default licence (non-exclusive distribution); quote, do not republish",
                    "abstract": abstract, "flags": ["possible prompt injection"] if flagged or f2 else [], "query": query})
    return out


def _inverted(idx: dict | None) -> str:
    if not idx:
        return ""
    pos = sorted((p, w) for w, ps in idx.items() for p in ps)
    return " ".join(w for _, w in pos)


def search_openalex(query: str, n: int = 10, get: Callable = _http_get) -> list[dict]:
    code, text = get(OPENALEX, {"search": query, "per-page": n, "filter": "has_abstract:true,type:article"})
    if code != 200:
        raise RuntimeError(f"OpenAlex answered HTTP {code}")
    out, now = [], datetime.now().isoformat(timespec="seconds")
    for w in json.loads(text).get("results", []):
        url = w.get("doi") or w.get("id")
        loc = w.get("primary_location") or {}
        abstract, flagged = clean_text(_inverted(w.get("abstract_inverted_index")))
        title, f2 = clean_text(w.get("title"))
        out.append({"id": source_id(url), "kind": "article", "provider": "OpenAlex", "url": url, "title": title,
                    "authors": [clean_text((a.get("author") or {}).get("display_name"))[0] for a in w.get("authorships", [])][:12],
                    "published": w.get("publication_date"), "retrieved_at": now,
                    "venue": ((loc.get("source") or {}).get("display_name")), "licence": loc.get("license") or "not stated by the source",
                    "abstract": abstract, "flags": ["possible prompt injection"] if flagged or f2 else [], "query": query,
                    "cited_by": w.get("cited_by_count")})
    return out


# ------------------------------------------------------------------ rule extraction (deterministic; never invents)
NUM = r"(\d{1,3})"


def _sent(text: str, m: re.Match) -> str:
    a = text.rfind(".", 0, m.start()) + 1
    b = text.find(".", m.end())
    return text[a: b + 1 if b > 0 else None].strip()


def _ma(text):
    m = re.search(rf"{NUM}[- ]day.{{0,60}}?{NUM}[- ]day .{{0,30}}?moving average|moving average.{{0,40}}?\(?{NUM}\s*,\s*{NUM}\)?", text, re.I)
    if not m:
        if re.search(r"moving average", text, re.I):
            return {"mechanism": "moving-average crossover", "status": "incomplete", "missing": ["both moving-average windows"],
                    "source_rule": _sent(text, re.search(r"moving average", text, re.I))}
        return None
    a, b = sorted(int(x) for x in m.groups() if x)[:2]
    if a == b or a < 2:
        return None
    spec = {"family": "trend", "features": [("fast", "sma", a), ("slow", "sma", b)],
            "entry": "fast > slow and prev(fast) <= prev(slow)", "exit": "fast < slow"}
    sent = _sent(text, m)
    stated_exit = re.search(r"(falls?|drops?|crosses?|moves?) below", sent, re.I)
    return {"mechanism": "moving-average crossover", "status": "complete", "missing": [], "source_rule": sent,
            "interpreted": [] if stated_exit else ["exit: SMA(fast) below SMA(slow), the standard definition of an SMA trading "
                                                   "rule; the source sentence states only the entry"],
            "interpretation": f"buy when SMA({a}) crosses above SMA({b}); sell when it falls below (long-only, daily bars)", "spec": spec}


def _tsmom(text):
    m = re.search(rf"(?:past|previous|prior|trailing)\s+{NUM}[- ]month (?:return|excess return|performance)|time[- ]series momentum.{{0,80}}?{NUM}[- ]month", text, re.I)
    if not m:
        if re.search(r"time[- ]series momentum", text, re.I):
            return {"mechanism": "time-series momentum", "status": "incomplete", "missing": ["look-back length"],
                    "source_rule": _sent(text, re.search(r"time[- ]series momentum", text, re.I))}
        return None
    months = int(next(x for x in m.groups() if x))
    if not 1 <= months <= 12:
        return None
    n = months * 21
    spec = {"family": "momentum", "features": [("ret", "roc", n)], "entry": "ret > 0", "exit": "ret < 0"}
    return {"mechanism": "time-series momentum", "status": "complete", "missing": [], "source_rule": _sent(text, m),
            "interpretation": f"hold while the trailing {months}-month return ({n} sessions) is positive (long-only version)", "spec": spec}


def _rsi(text):
    m = re.search(rf"RSI\s*\(?{NUM}?\)?[^.]{{0,40}}?(?:below|under|less than|<)\s*{NUM}", text, re.I)
    if not m:
        return None
    n, lo = m.group(1), int(m.group(2))
    x = re.search(rf"(?:above|over|exceeds|>)\s*{NUM}", text[m.end(): m.end() + 120], re.I)
    missing = [k for k, v in (("RSI length", n), ("exit level", x)) if not v]
    if missing:
        return {"mechanism": "RSI threshold reversion", "status": "incomplete", "missing": missing, "source_rule": _sent(text, m)}
    spec = {"family": "mean_reversion", "features": [("osc", "rsi", int(n))], "entry": f"osc < {lo}", "exit": f"osc > {int(x.group(1))}"}
    return {"mechanism": "RSI threshold reversion", "status": "complete", "missing": [], "source_rule": _sent(text, m),
            "interpretation": f"buy when RSI({n}) < {lo}; sell when it rises above {x.group(1)}", "spec": spec}


def _breakout(text):
    m = re.search(rf"{NUM}[- ](day|week)s? (?:high|maximum|channel|breakout)", text, re.I)
    if not m:
        return None
    n = int(m.group(1)) * (5 if m.group(2).lower() == "week" else 1)
    x = re.search(rf"{NUM}[- ](day|week)s? (?:low|minimum)", text, re.I)
    if not x:
        return {"mechanism": "N-period breakout", "status": "incomplete", "missing": ["exit rule"], "source_rule": _sent(text, m)}
    k = int(x.group(1)) * (5 if x.group(2).lower() == "week" else 1)
    spec = {"family": "breakout", "features": [("hi", "highest", n), ("lo", "lowest", k)], "entry": "close >= hi", "exit": "close <= lo"}
    return {"mechanism": "N-period breakout", "status": "complete", "missing": [], "source_rule": _sent(text, m),
            "interpretation": f"buy at a {n}-session high; sell at a {k}-session low", "spec": spec}


def _xs_reversal(text):
    m = re.search(r"(short[- ]term|weekly|monthly) reversal|past (week|month)'?s? losers", text, re.I)
    if not m:
        return None
    return {"mechanism": "cross-sectional short-term reversal", "status": "incomplete",
            "missing": ["cross-sectional ranking is not expressible in the per-stock rule grammar", "holding period"],
            "source_rule": _sent(text, m)}


EXTRACTORS = (_ma, _tsmom, _rsi, _breakout, _xs_reversal)
CLAIM = re.compile(r"[^.]{0,400}(?:annuali[sz]ed|sharpe|abnormal return|outperform|excess return|win rate|profitab)[^.]{0,400}\.", re.I)


def extract(src: dict) -> list[dict]:
    """Methodologies a source states, with the exact sentence, VEGA's interpretation and what is missing."""
    if src.get("flags"):
        return []                                                    # possible injection: not used for extraction
    text = f"{src.get('title', '')}. {src.get('abstract', '')}"
    out = []
    for fn in EXTRACTORS:
        r = fn(text)
        if r:
            claims = [c.strip() for c in CLAIM.findall(text)][:3]
            out.append({**r, "claims": claims})
    return out


def card(src: dict, m: dict) -> dict:
    """A research knowledge card (stored in the Registry next to the hypothesis it becomes)."""
    return {"source": {k: src.get(k) for k in ("id", "provider", "kind", "url", "title", "authors", "published", "retrieved_at",
                                                "venue", "licence", "query", "cited_by", "flags")},
            "mechanism": m["mechanism"], "status": m["status"], "missing": m["missing"], "interpreted": m.get("interpreted", []),
            "source_rule": m["source_rule"], "interpretation": m.get("interpretation"),
            "claimed_performance": m.get("claims", []), "claim_status": "author's claim; not evidence",
            "required_data": ["daily OHLCV, NSE equities"] if m["status"] == "complete" else [],
            "instruments": ["NSE cash equities (long-only)"], "timeframe": "1d",
            "sizing_assumption": "equal weight across up to 5 positions (VEGA default; the source's sizing is not adopted)",
            "falsification": "net expectancy after charges not above zero on the sealed holdout, or no edge over the simpler "
                             "rule and buy and hold on the same sessions",
            "known_weaknesses": ["abstract-level rule: the paper may specify details the abstract omits",
                                 "evidence from another market and period: transfer to NSE is itself the hypothesis"],
            "independent_status": "unverified", "rule_spec": m.get("spec")}


def to_spec(c: dict, src: dict) -> "StrategySpec | None":
    from nseql.contracts.spec import Feature
    m = c.get("rule_spec")
    if not m:
        return None
    sid = "ext_" + hashlib.sha256((src["url"] + c["mechanism"] + json.dumps(m, sort_keys=True)).encode()).hexdigest()[:10]
    return StrategySpec(
        id=sid, family=m["family"], origin=f"external:{src['url']}",
        hypothesis=f"{c['mechanism'].capitalize()} as stated in '{src['title'][:120]}' earns more than its costs on NSE equities",
        falsification=c["falsification"], features=[Feature(name=a, fn=fn, n=n) for a, fn, n in m["features"]],
        entry=m["entry"], exit=m["exit"], rationale=f"source rule: {c['source_rule'][:300]}; interpretation: {c['interpretation']}")
