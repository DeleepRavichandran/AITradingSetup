# NSE AI Quant Lab

An autonomous quantitative research and paper-trading platform for India's National Stock
Exchange: an event-driven backtester with an exact cash ledger, a team of research agents that
propose, code, test and criticise strategies, and a web dashboard over all of it.

**Research and paper trading only.** Live order routing is built but disabled, and cannot be
enabled by any agent or through the API. Nothing here predicts or promises profit.

> The repository ships with a **synthetic** fixture market (symbols prefixed `SYN`). It proves
> the machinery works. It says nothing about real markets. To research real instruments you
> must import data you are licensed to use — see [docs/DATA_PROVENANCE.md](docs/DATA_PROVENANCE.md).

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
nseql fixtures                                   # generate the synthetic dataset
nseql backtest sma_cross --end 2023-05-24 --trades
nseql research --iterations 3                    # hypothesis -> code -> sandbox -> audit -> decision
pytest -q                                        # 315 tests (the sandbox tests need Linux)
```

Dashboard (two terminals):

```bash
export NSEQL_ALLOW_INSECURE_LOCAL=true           # this machine only; servers need NSEQL_API_TOKEN
nseql serve                                      # API on http://127.0.0.1:8000
cd apps/web && npm install && npm run dev        # UI on http://localhost:3000
```

To reach the dashboard from anywhere (phone included), deploy the Docker stack behind HTTPS:
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). On a Windows laptop: [docs/WINDOWS.md](docs/WINDOWS.md).

Getting ready for real data (each step needs your Kite Connect subscription or files you hold):

```bash
nseql kite-login                                   # once a day
nseql import-kite kite_2026 --symbols RELIANCE,TCS,INFY --start 2024-01-01 --licence "Kite Connect, personal research"
nseql corporate-actions kite_2026                  # unlisted splits/bonuses; attach confirmed ones with --file
nseql import-tradingview tv_2025 "NSE_RELIANCE, 1D.csv" "NSE_TCS, 1D.csv" --licence "TradingView export, personal research"   # no Kite? use chart exports
nseql holidays nse_holidays_2026.csv --source "NSE circular ..."
nseql events --file results_and_macro.csv --source "exchange filings; RBI/Fed calendars" --expiries 2024-01-01 2026-12-31
nseql import-context --start 2023-01-01 --licence "Kite Connect, personal research"   # VIX, sectors, rupee, crude, gold
nseql context-test --dataset kite_2026             # does any context filter beat a placebo?
```

Paper-trade a screener pick: start a session with strategy `screened_config` and params `{"key": "<16-char key>"}`.

## Check a paper strategy after costs

Run these commands from an installed checkout. They use the local minute engine, never connect to a
broker and never change the active portfolio. The existing live-feed simulator still has its original
discount profile. The comparisons below explicitly select the Angel One equity scenario.

```bash
python -m nseql.screening.edge_check --fixture
python -m nseql.screening.edge_check --dataset angel_minute
```

The first command checks the plumbing with generated bars. The second reads a previously imported
one-minute dataset, verifies its files and uses the historical validation protocol. It registers the
date boundaries if they are absent and excludes the dates used to design the paper rules from
23 November 2026 onwards. A previously examined historical period remains exploratory. For a
separate diagnostic, use a local paper ledger and specify the first evaluation date, for example

```bash
python -m nseql.screening.edge_check --ledger experiments/screening/live_angelone_100000_r2_v14/screening.sqlite --from-day 2026-12-01
```

Use a consistent copy of a closed ledger. The reader uses SQLite read-only mode and only on-time bars.
This replay cannot reconstruct live poll delays. Supply at least six earlier sessions and one
evaluation session. Use `--capital` for starting INR (default 100000) and `--out` for a new directory.
The default output goes under `experiments/edge_check/`. The run records its assumptions in
`manifest.json`, its daily results in `report.json`, and fills in one JSON-lines file per account.

### How to read the result

- The control follows the ranked intraday rules. The candidate may buy only when its rule family and
  timeframe earned positive mean net returns across earlier active days even after dropping the best
  day. It requires 20 completed trades over at least eight active days within the last 60 sessions.
  The separate control keeps collecting evidence while the candidate waits. The candidate's own
  established losses and a nonpositive score after estimated impact and portfolio penalties can veto
  an entry. Those thresholds are research choices.
- All accounts start evaluation with equal fresh capital and indicators warmed on the same five
  sessions. All request square-off at 15:10 IST. The stress account doubles spread and impact and
  adds one minute of fill delay. The paper model includes charges, tick rounding and participation
  limits. Slippage is already in the net result. Daily drawdown uses closing equity.
- The report compares paired daily returns with cash and the control. A historical result requires
  at least 60 sessions and 100 closed candidate trades, positive net returns, positive lower 95%
  block-bootstrap bounds against both references and under stress, and no worse closing drawdown
  than the control. Missing sessions, thin coverage or overnight positions prevent qualification.
  Include a complete holiday file in `experiments/holidays.json` to distinguish holidays from
  missing weekdays. Synthetic, hand-selected and ledger runs are always diagnostic.
- A passing replay only nominates the candidate for a separate forward paper test. Reusing a
  dataset or trying many rules can inflate results. The watchlist can have survivorship bias.
  Confirm costs against contract notes before interpreting any result. The [Angel One equity
  tariff](https://www.angelone.in/support/charges-and-cashbacks/brokerage-charges) here is a
  fixed scenario applied to every session, with a ₹5 minimum and ₹20 cap on 0.1% per executed
  order. The separate [delivery DP charge](https://www.angelone.in/support/charges-and-cashbacks/dp-depository-participant-charges)
  does not apply to this intraday comparison. Dated statutory assumptions are in
  `packages/instruments/rules/charges_in.json`. Some historical rates remain unverified.

## What works today

| Area | Status |
|---|---|
| Event-driven backtester: equities, futures (daily MTM, expiry, rolls), options (own premium history, expiry settlement), multi-leg, margin, corporate actions, dated statutory charges | Implemented, tested |
| Declarative strategy specs → generated Python → static validation → sandboxed execution | Implemented, tested |
| Nine research agents, budgeted research loop, experiment memory, single-use sealed out-of-sample set | Implemented, tested |
| Walk-forward, bootstrap, Monte Carlo, deflated Sharpe, FDR control, cost / parameter / stress sensitivity | Implemented, tested |
| Portfolio simulation on one shared ledger | Implemented (library strategies) |
| Paper trading on replayed bars, kill switch, safety halts, reconciliation | Implemented, tested |
| Learning Brain: memory, procedural and meta-learning, self-criticism, versioned self-modification with human promotion and rollback; 49,728-configuration screening (82,880 with context filters) | Implemented — **has not yet shown an out-of-sample improvement** (see docs/LEARNING_BRAIN.md) |
| 19-page dashboard on live API data | Implemented |
| Import of real NSE data | **Blocked** — needs files/credentials you are licensed to use |
| Live market-data stream | **Blocked / not implemented** |
| Market context (India VIX, sectors, rupee, crude, gold), scheduled events (results, RBI, Budget, Fed, expiry), placebo test for context filters | Implemented, tested on synthetic data — **not yet run on real data** |
| NSE holiday list, split/bonus detection, paper trading of screener picks | Implemented, tested |
| One-minute screening loop: intraday + swing, up to 50,000 configurations, idempotent, crash recovery, volume-capped fills with spread/impact, one shared capital pot with exposure and daily-loss limits, Strategy Monitor page | Implemented, tested on a **replayed / synthetic** feed (docs/SCREENING.md); live 1-minute feed **not implemented** |
| Kite adapter, WhatsApp alerts, LLM-backed agents | **Unverified** — mock-tested, need your credentials |
| Upstox, Angel One, currency / commodity / rate derivatives, tick data | **Not implemented** |

The authoritative list, with limitations, is [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md).
The running system reports the same statuses on its Command Center page.

## Repository layout

```
apps/web/              Next.js dashboard
services/api/          FastAPI backend (the only thing the dashboard talks to)
services/data/         dataset store, fixtures, quality checks, adapters, event store
services/backtester/   engine, execution simulator, ledger, margin, run harness
services/research/     registry, validation toolkit, sandbox, research loop
services/risk/         pre-trade limits, kill switch, portfolio construction
services/paper-trading/ feeds and paper session
services/execution/    live gate, order router, broker adapters
services/notify/       WhatsApp notifier
packages/              instruments & rules, indicators, strategies, analytics, typed contracts
agents/                the research team and optional LLM client
tests/                 unit, integration, regression (golden), acceptance
infra/                 Dockerfiles, compose, Caddy
docs/                  architecture, status, policies, journal
datasets/ experiments/ git-ignored: private data and generated output never enter the repo
```

All Python is one import namespace, `nseql`, mapped onto those folders in `pyproject.toml`.

## Documents

[Architecture](docs/ARCHITECTURE.md) · [Implementation status](docs/IMPLEMENTATION_STATUS.md) ·
[Test report](docs/TEST_REPORT.md) · [Data provenance](docs/DATA_PROVENANCE.md) ·
[Risk policy](docs/RISK_POLICY.md) · [Live readiness checklist](docs/LIVE_READINESS_CHECKLIST.md) ·
[Research journal](docs/RESEARCH_JOURNAL.md) · [Learning Brain](docs/LEARNING_BRAIN.md) · [One-minute screening](docs/SCREENING.md) · [V5 status](docs/PLATFORM_V5_STATUS.md) · [Windows](docs/WINDOWS.md) · [Audit, Nov 2026](docs/AUDIT_2026-11.md) · [Deployment](docs/DEPLOYMENT.md) · [Contributing](CONTRIBUTING.md)
