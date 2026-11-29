"""Autonomous edge discovery (phase 2026-11-29): semantic deduplication, the independent implementation verifier, the
research scout and the Head of Desk. Network-free: external sources are exercised through a recorded transport."""
from pathlib import Path

import pytest

from nseql.contracts.spec import Feature, StrategySpec
from nseql.research import triple_rsi as TR
from nseql.research import verify as VF

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "datasets"


def _rsi_spec(**kw):
    base = dict(id="a", family="mean_reversion", hypothesis="Oversold stocks rebound enough to beat costs over days",
                falsification="Net expectancy after charges is not above zero on the sealed holdout",
                features=[Feature(name="r5", fn="rsi", n=5), Feature(name="slow", fn="sma", n=200)],
                entry="r5 < 30 and close > slow", exit="r5 > 50")
    base.update(kw)
    return StrategySpec(**base)


def test_semantic_hash_ignores_cosmetics_but_not_rules():
    a = _rsi_spec()
    renamed = _rsi_spec(id="renamed_by_someone_else", family="momentum", hypothesis="A completely different story about markets",
                        features=[Feature(name="trend200", fn="sma", n=200), Feature(name="osc", fn="rsi", n=5)],
                        entry="trend200 < close and 30 > osc", exit="osc > 50")
    assert a.structural_hash() != renamed.structural_hash()                      # the old identity was fooled
    assert a.semantic_hash() == renamed.semantic_hash()                          # the same claim
    assert a.semantic_hash() != _rsi_spec(entry="r5 < 25 and close > slow").semantic_hash()      # a different threshold
    assert a.semantic_hash() != _rsi_spec(features=[Feature(name="r5", fn="rsi", n=4), Feature(name="slow", fn="sma", n=200)]).semantic_hash()
    nested = _rsi_spec(entry="(close > slow) and (r5 < 30)")
    assert a.semantic_hash() == nested.semantic_hash()


def test_wilder_rsi_matches_hand_calculation():
    c = VF.indicator_check()
    assert c["ok"], c


def test_reference_signals_are_causal_under_future_perturbation():
    from nseql.data.store import Dataset
    ds = Dataset(DATA / "synthetic_v1")
    assert VF.perturbation_check(TR.spec(), ds.bars(ds.symbols("1d")[0], "1d"))["ok"]


@pytest.mark.slow
def test_verifier_passes_correct_code_and_catches_wrong_code():
    """The sandboxed Triple RSI trades exactly what the independent reference reading says; code generated from a
    subtly different rule (RSI < 35 instead of < 30) is caught even though it runs fine."""
    from nseql.data.store import Dataset
    syms = Dataset(DATA / "synthetic_v1").symbols("1d")[:4]
    ok = VF.parity_check(TR.spec(), DATA, "synthetic_v1", syms, "2021-01-01", "2023-12-29")
    assert ok["ok"] and ok["entries_compared"] >= 20 and ok["causal"], ok
    wrong = TR.spec().model_copy(update={"entry": TR.spec().entry.replace("rsi5 < 30", "rsi5 < 35")})
    bad = VF.parity_check(TR.spec(), DATA, "synthetic_v1", syms, "2021-01-01", "2023-12-29", implementation=wrong)
    assert not bad["ok"] and bad["problems"]
