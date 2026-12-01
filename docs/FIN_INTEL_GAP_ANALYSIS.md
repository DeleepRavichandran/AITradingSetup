# Financial Intelligence & Evidence upgrade: repository gap analysis

Starting commit: `e5a4d80` (branch `feature/core-correctness`, rechecked against origin on 2026-12-01).

## What the labels mean

| Label | Meaning |
|---|---|
| **Verified** | Implemented and covered by tests that ran in this session or in a recent full run, with real-market use where stated. |
| **Unverified** | Implemented, but tested only on synthetic data, a fixture or a mock. Not proven on real data. |
| **Partial** | Some of the requirement exists. The rest is listed. |
| **Missing** | Not in the repository. |
| **Blocked** | Needs something outside the repository: access, a licence, a credential or an operator decision. |

## Network findings (2026-12-01)

This cloud environment could reach none of the requested sources. On request, the operator allowed five
free official hosts: ECB data API, US Treasury, MoSPI API, AMFI and RBI DBIE. The live lab runs on the
operator's laptop, which has its own internet access.

## 4. Market data integrity (P0)

| Capability | Status | Where / what is missing |
|---|---|---|
| Invalid OHLC relationships | Verified | `store.bar_defect`; `test_corrupt_bars_are_quarantined_never_traded` |
| Implausible volume / price discontinuity (30 Nov) | Verified on stored real candles 23–30 Nov | `store.bar_suspect` (e5a4d80). Heuristic: it catches the observed failure, not every possible one. |
| Duplicate conflicting candles | Verified | `event_conflicts`, first value wins, never overwritten |
| Late / out-of-order candles | Verified | `late=1`, not applied; catch-up handling (3bcb4e4) |
| Missing candles | Partial | Counted in the RCA data section; no per-minute gap record |
| Stale data | Partial | `BrokerMinutePoller.health()` lists stale symbols and the dashboard shows them; no stored stale-episode record |
| Wrong trading-session timestamps | **Missing** | Candles outside 09:15–15:30 are not refused |
| Corporate-action inconsistencies | Partial | `services/data/corporate.py` finds split-shaped gaps in daily data; the live minute feed is not checked |
| Wrong instrument mapping | Partial | The scrip master resolves tokens; no cross-check of a token's price against an independent quote |
| Provider schema changes | Partial | `AngelOneClient.parse` assumes 6 columns; a changed answer raises an error but is not recorded |
| Raw provider payload retention | **Missing** | The poller keeps only parsed rows. **This is why the 30 Nov root cause cannot be proven:** the raw Angel answer was not kept. |
| Provider / receive / ingest timestamps | Partial | `events.received_at` (ingest) and the candle `ts` exist; the provider's raw timestamp string is not kept |
| Data fingerprints and revision history | Partial | Dataset versions are fingerprinted and archived (store.py); live candles are not |
| Independent source reconciliation | **Missing** | No second live source on the laptop. Kite is coded but not configured. |
| Quarantine excluded from fills, stops and valuation | Verified | Quarantined candles never reach the engine (`test_suspect_candles_never_fill_an_exit…`) |
| Quarantine excluded from research labels | Partial | Replays read `events`, so they exclude it; RCA labels read stored candles, so they also exclude it from e5a4d80 onwards. Not tested. |
| Unresolved protective exit is shown and alerted | **Missing** | An exit waits for a good candle, but nobody is told it is waiting |

## 5–8. Point-in-time evidence and sources

| Capability | Status | Where / what is missing |
|---|---|---|
| Point-in-time news / events store | Unverified | `services/data/events.py`: `published_at`, as-of queries; CSV only, no vendor feed |
| Point-in-time quarterly results | Unverified | `services/data/financials.py`: refuses rows with no filing time; operator CSV only |
| Scheduled events (RBI, Budget, FOMC, expiry) | Unverified | `services/data/scheduled.py` |
| Unified observation model (entity, unit, currency, period, publication / first-seen / retrieval times, revisions, licence) | **Missing** | Each store has its own partial schema |
| Append-only raw documents with fingerprints | Partial | Bhavcopy copies raw files; nothing else does |
| Revision / vintage history (ALFRED-style) | **Missing** | |
| Source registry with health, licence, rate limits, cost | **Missing** | Readiness rows cover Angel, Kite and WhatsApp only |
| Authorization gate (no automatic access to unapproved sources) | Partial | News feeds come from an operator list; there is no general gate |
| RBI, MoSPI, SEBI, NSDL/CDSL | **Missing** (hosts allowed 2026-12-01) | |
| NSE/BSE filings, corporate actions, bulk deals | Blocked | No documented API for automated access. Automated scraping is not authorized. Manual import (bhavcopy, corporate-action CSV) exists. |
| AMFI NAV | Unverified | `services/data/funds.py` parses the documented layout; no real file downloaded yet |
| SEC EDGAR | Blocked | Fair-access policy needs a declared contact in the User-Agent; operator decision needed |
| FRED / ALFRED | Blocked | Needs a free API key (operator) and the host allowed |
| US Treasury, ECB | **Missing** (hosts allowed) | |
| CFTC | **Missing** (not allowed yet) | |

## 9–15. Market and company intelligence

| Capability | Status | Where / what is missing |
|---|---|---|
| Mission Control, heatmaps, breadth, sector view | Verified (live data) | `/` Mission Control, `/heatmaps`, `services/screening/heatmaps.py` |
| Market regime | Verified | `services/brain/regime.py` and the heatmap regime views |
| Institutional flows (FII/DII) | **Missing** | needs NSDL/CDSL or NSE data |
| Catalyst intelligence | Partial | News tone and attention in the Fundamental Agent; no event study or "unknown reason" output |
| Supply-chain / relationship graph | **Missing** | |
| Automated fundamentals | Partial / Blocked | Operator CSV import only; no authorized automated filings source |
| Valuation and peers | Partial | The dossier shows price metrics; no P/E, EV/EBITDA or peer tables (needs fundamentals) |
| Earnings surprise / PEAD | **Missing** | Must not use an expectation that did not exist before the release |
| Macro / cross-asset | Partial | `services/data/context.py`: VIX, sectors, USDINR, crude, gold, with the correct lag; no rates, yields or inflation |

## 16–20. Assistant, brain, validation

| Capability | Status | Where / what is missing |
|---|---|---|
| Ask VEGA, grounded and read-only | Verified (internal records) | `services/research/copilot.py`: deterministic routing; names the records it read; refuses unknown questions. Has no access to external evidence. |
| Separating observed fact, calculation, finding and hypothesis in answers | Partial | Answers cite records but do not label claim types |
| Research Desk, Scout, knowledge cards, semantic dedup | Verified | `services/research/desk.py`, `scout.py` (76d019b) |
| Triple RSI study | Verified (synthetic plus reference interpreter) | `services/research/triple_rsi.py`; `tests/integration/test_discovery.py` |
| NIFTY 0.4011% level study | Unverified (needs real NIFTY minute data) | `services/screening/level_study.py` |
| A / B / B0 ablations, placebo, holdout, BH | Verified (synthetic) | `history_validation.py`, `feature_study.py`, `validation_protocol.py` |
| Feature status gate (experimental features cannot reach trading) | Partial | The trading/brain import boundary is enforced (`integrity.TRADING_SOURCES`); no per-feature status registry |
| Failed hypotheses kept in memory | Verified | Research registry and integrity ledger |
| Real-money trading disabled | Verified | `LIVE_TRADING_ENABLED=false`; the live gate |

## Order of work in this phase

1. **P0:**
   - raw payload retention and fingerprints, with provider and receive times;
   - session-time check;
   - stale-episode and unresolved-exit alerts;
   - a discrepancy table and reconciliation of 1-minute candles against Angel's daily candle. This is
     labelled same-provider, not independent.
2. **Evidence warehouse and source registry:** one append-only model with revisions and as-of queries,
   and an authorization gate.
3. **Real connectors where reachable:** ECB, US Treasury, MoSPI, AMFI, RBI. Real records ingested and
   counted.
4. **Rules that must hold before any intelligence feature:**
   - a relationship needs evidence, and anonymous concentration stays anonymous;
   - an earnings surprise needs a frozen expectation;
   - a feature gate keeps experimental features out of trading.
5. **Interface:** a Data Observatory page with sources, health and quarantine, and Ask VEGA answering
   from the warehouse with labelled claim types.
