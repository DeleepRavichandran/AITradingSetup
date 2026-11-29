# Research desk: autonomous edge discovery (phase 2026-11-29)

The goal is one excellent, self-improving trading bot, not thousands of strategies. The research desk connects existing
machinery into one workflow. It finds published methodologies, states exactly what each source claims, verifies that
the code implements it, tests it scientifically and records what was learned. A rejected strategy is a valid outcome.

Existing parts reused (none rebuilt):
- `ResearchLoop`: development, validation, the `SkepticalQuantAuditor`, `RiskPortfolioAgent`, `LearningAgent` and
  sealed evaluation.
- The `StrategySpec` contract and code generator.
- The sandbox.
- The `Registry`.
- `research_agenda` and `validation_protocol`.

## Workflow (`services/research/desk.py`, command `research-desk`)

| Task | What it does |
|---|---|
| plan | Chooses the least-searched research topic. A topic is searched again only after 30 days. |
| scout | Searches arXiv (q-fin) and OpenAlex. Stores every source record, extracts knowledge cards, deduplicates them semantically and queues the complete, new ones. |
| research | Checks that the data exists. Verifies the implementation independently. Runs the existing research loop. Records the outcome on the card. |

The queue lives in the Registry (`desk_tasks`), so a restart resumes where it stopped.
- A failed task is retried once, then recorded as failed.
- Research yields to market hours: nothing starts during the session.
- The desk can place no orders and change no limits.

## Sources and trust (`services/research/scout.py`)

- **Sources:** open, read-only metadata APIs only (arXiv, OpenAlex; Crossref is allowed for later). No scraping and
  no paywalled full text.
- **Provenance:** every source records its url, authors, publication date, retrieval time, venue and licence as the
  API states it.
- **Untrusted text:** retrieved text is data. It is cleaned and bounded, never executed and never given to a model as
  instructions. Text that tries to instruct ("ignore previous instructions", ...) is flagged and excluded from rule
  extraction. Generated strategy code runs only in the sandbox, without network, credentials or a writable
  filesystem.
- **Extraction:** deterministic patterns (moving-average crossover, time-series momentum, RSI thresholds, N-period
  breakout, short-term reversal). A methodology is:
  - "complete" only if every number is stated in the source;
  - otherwise "incomplete", with what is missing.

  A field VEGA had to interpret is labelled as such: for example, the standard exit of an SMA rule when the source
  states only the entry.
- **Claims:** performance claims are recorded as claims, never as evidence.

## Knowledge cards (Registry table `knowledge_cards`)

Each card records:
- source and provenance;
- the source sentence (the rule as stated) and VEGA's interpretation, kept separate;
- interpreted and missing fields;
- required data, instruments and timeframe;
- the sizing assumption (VEGA's default, not the source's);
- the claimed performance;
- falsification criteria;
- known weaknesses;
- the semantic duplicate it matches, if any;
- the independent research status, linked to its hypothesis, experiment and verification.

## Semantic deduplication (`StrategySpec.semantic_hash`)

Two specs are one research claim when their canonical forms are equal. The canonical form:
- renames each feature by what it computes (function, source, window);
- sorts commutative and/or operands, and flattens nested ones;
- writes comparisons one way round;
- drops family, id and prose.

A renamed or reworded rule therefore gets no fresh research claim, and no second sealed look either (sealed access
is keyed by structure). Signal-equivalence testing (different formulas that fire on the same days) is not built yet.

## Independent implementation verifier (`services/research/verify.py`)

"The code runs" is not a pass. The sandboxed generated code must trade exactly what an independent reading of the
rules says:
1. **Reference implementation.** A separate vectorised interpreter of the spec, with its own Wilder RSI, SMA and
   lags. It reads split-adjusted prices, the same basis as the backtester (this was found by the verifier itself: a
   2:1 split made the raw-price reference disagree).
2. **Indicator check.** The Wilder RSI matches a hand-worked example (the arithmetic is in the source).
3. **Entry and exit parity.** Every closed trade's entry is the next session after a reference signal, and vice
   versa. At least 10 entries must be compared, widening to 50 stocks; otherwise the result is "inconclusive", never
   a pass.
4. **Causality.** Fills come strictly after the signal bar.
5. **Future-data perturbation.** Changing every bar after T changes no signal at or before T.

A mutation test proves the check catches code generated from a subtly different rule (RSI < 35 instead of < 30).

## The two operator examples

- **Triple RSI** (`triple_rsi.py`): reproduced as stated. The 90% win-rate claim is recorded, never optimised for.
  There is one ablation per condition, plus RSI(2) and plain RSI(5) baselines.
- **NIFTY 0.4011% level** (`screening/level_study.py`, command `level-study`): a market-behaviour hypothesis, never a
  strategy. The definitions are fixed before data, and comparisons include nearby levels, random levels, the
  opening-range low and a volatility-scaled level, with BH correction.

## First runs (evidence: `docs/research_runs/desk_cycle_2026-11-29.json`)

The runs used real external discovery and **synthetic price data** (`synthetic_v1`), so none of the research outcomes
says anything about NSE.
- **Sources:** 115 retrieved by the desk itself, giving 38 cards. Of these, 30 are incomplete (the rules are not fully
  stated in the abstract) and none was flagged.
- **Discovered:**
  - Rule: "Golden Cross" SMA(50/200).
  - Source: Metghalchi, Durmaz, Cloninger and Farahbod, "Trading rules and excess returns: evidence from Turkey"
    (2021, doi:10.1108/imefm-01-2020-0043).
  - Interpretation: the exit is interpreted.
  - Status: verification **inconclusive** (too few closed trades on this data to compare), so no backtest result is
    believed.
- **Operator-supplied:** Triple RSI, its 4 ablations and 2 baselines were all **verified**, then **rejected** on
  synthetic data (no development edge, fragile to costs, not better than random entries).

## Not done, or blocked

- **Real NSE evidence.** Needs the laptop's real data: daily history long enough for 200-day rules, and NIFTY 1-minute
  bars for the level study. The laptop runs Windows, where the sandbox needs Docker Desktop (WSL2); the readiness
  panel shows "Research sandbox: blocked" until then.
- **Signal-equivalence deduplication** (different formulas, same signals).
- **Cross-sectional strategies** (ranking across stocks) are not expressible in the per-stock grammar. They are
  recorded as incomplete.
- **Original hypotheses.** Hypotheses from VEGA's own evidence (losing patterns, gate reviews) come from
  `research_agenda` as questions. Executing them needs minute-engine variants (as B and B0 do); only B and B0 are
  wired in so far.
