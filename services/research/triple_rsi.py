"""Triple RSI (external claim, operator-supplied example): a daily mean-reversion rule.

Source rules as supplied (an internet claim of a ~90% win rate; the win rate is NOT an optimisation target):
  entry  Wilder RSI(5) < 30; RSI(5) fell on each of the last three trading days; RSI(5) < 60 three trading days earlier;
         close > SMA(200)
  exit   RSI(5) crosses above 50
Execution is next-session (the backtester fills market orders at the next bar's open). Ablations drop one entry
condition each; comparisons are RSI(2) reversion, plain RSI(5) < 30 reversion, cash, buy and hold and the incumbent.
"""
from __future__ import annotations

from nseql.contracts.spec import Feature, StrategySpec

SOURCE = {"claim": "about 90% winning trades (external, unverified)", "origin": "operator-supplied example (phase prompt 2026-11-29)",
          "rules_complete": True, "interpretation": "'falling for three consecutive days' = RSI today < yesterday < 2 days ago < 3 days ago"}
CONDITIONS = {
    "oversold": "rsi5 < 30",
    "falling3": "rsi5 < prev(rsi5) and prev(rsi5) < prev2(rsi5) and prev2(rsi5) < prev3(rsi5)",
    "was_below_60": "prev3(rsi5) < 60",
    "uptrend": "close > sma200",
}
EXIT = "rsi5 > 50 and prev(rsi5) <= 50"
FEATURES = [Feature(name="rsi5", fn="rsi", n=5), Feature(name="sma200", fn="sma", n=200)]


def spec(drop: str | None = None) -> StrategySpec:
    conds = [v for k, v in CONDITIONS.items() if k != drop]
    tag = f"_no_{drop}" if drop else ""
    return StrategySpec(
        id=f"triple_rsi{tag}", family="mean_reversion", origin="external:triple-rsi" + (f" ablation -{drop}" if drop else ""),
        hypothesis="Stocks in a long-term uptrend whose short RSI has fallen three days in a row into oversold territory "
                   "rebound enough to beat costs before RSI recovers above 50" + (f" (ablation without '{drop}')" if drop else ""),
        falsification="Net expectancy after charges is not above zero on the sealed holdout, or it does not beat the simpler "
                      "RSI reversion rule and buy and hold on the same sessions",
        features=FEATURES if drop != "uptrend" else FEATURES[:1], entry=" and ".join(f"({c})" for c in conds), exit=EXIT,
        regime_assumptions=["long-term uptrend (close above SMA 200)"],
        expected_failure_modes=["bear markets: the uptrend filter removes most signals", "few trades: high variance in the win rate"],
        rationale="external claim reproduced as stated; ablations test whether each condition adds value")


def comparisons() -> list[StrategySpec]:
    out = [spec()] + [spec(drop=k) for k in CONDITIONS]
    out.append(StrategySpec(id="rsi2_reversion", family="mean_reversion", origin="baseline",
                            hypothesis="A plain two-day RSI below 10 in an uptrend rebounds enough to beat costs (simpler baseline)",
                            falsification="Net expectancy after charges is not above zero on the sealed holdout",
                            features=[Feature(name="rsi2", fn="rsi", n=2), Feature(name="sma200", fn="sma", n=200)],
                            entry="rsi2 < 10 and close > sma200", exit="rsi2 > 50"))
    out.append(StrategySpec(id="rsi5_plain", family="mean_reversion", origin="baseline",
                            hypothesis="A plain five-day RSI below 30 rebounds enough to beat costs (the triple rule's simplest core)",
                            falsification="Net expectancy after charges is not above zero on the sealed holdout",
                            features=[Feature(name="rsi5", fn="rsi", n=5)], entry="rsi5 < 30", exit=EXIT))
    return out
