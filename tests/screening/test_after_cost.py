"""Execution regressions on tiny deterministic paper orders."""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from nseql.instruments.models import Instrument, Kind
from nseql.instruments.rules import BrokerageProfile, ChargeSchedule
from nseql.screening.engine import ScreeningEngine
from nseql.screening.execution import ExecConfig
from nseql.screening.experiment import STRESS
from tests.screening.scripted import build, rules


@pytest.mark.parametrize("product", ["MIS", "CNC"])
def test_angel_minimum_and_cap_are_per_order(product):
    schedule = ChargeSchedule(brokerage=BrokerageProfile.angel_equity())
    inst = Instrument("AAA", Kind.EQ)
    paid = value = 0
    for qty, expected in [(1, 500), (9, 500), (90, 1000), (200, 2000), (1, 2000)]:
        fill = schedule.compute(inst, 1, qty, 10000, product, date(2026, 12, 10),
                                order_value_before_paise=value, brokerage_paid_before_paise=paid)
        paid += fill.brokerage
        value += 10000 * qty
        assert paid == expected
    assert schedule.brokerage_rupees(inst, product, 0) == 0
    assert BrokerageProfile.zero().eq_min == 0
    assert ChargeSchedule().brokerage_rupees(inst, "MIS", 10000) == pytest.approx(3)


def engine():
    return ScreeningEngine(build([("AAA", True)], ["AAA"]), ExecConfig(), rules(100_000, per_trade_pct=0.1))


def test_split_basis_reconciles_after_partial_exit_and_restart():
    e = engine()
    t = pd.Timestamp("2026-12-10 10:00")
    initial = e.x.cash
    e.pend[0] = 1
    e.x._apply(0, 1, 2, 100, t)
    e.x._apply(0, 1, 1, 100.05, t)
    e.x._close_order(0, "filled", "")
    assert e.x.entry_basis[0] == 30005
    legacy = e.state()
    del legacy["x_entry_basis"]
    restored = engine()
    restored.load(legacy)
    assert restored.x.entry_basis[0] == 30005
    e.pend[0] = -1
    e.x._reset_order(0)
    first = e.x._apply(0, -1, 1, 101, t)
    restarted = engine()
    restarted.load(e.state())
    last = restarted.x._apply(0, -1, 2, 101.05, t)
    result = restarted.x._close_order(0, "filled", "")
    assert restarted.x.entry_basis[0] == 0
    assert first["realized_paise"] + last["realized_paise"] == result["realized_paise"] == restarted.x.cash - initial
    assert restarted.x.alloc.ev_sum[0] == pytest.approx(result["realized_paise"] / 30005)


@pytest.mark.parametrize("when,low", [("10:02", 98.0), ("15:15", 100.0)])
def test_protection_cancels_remaining_buy_and_only_exits_filled_shares(when, low):
    e = engine()
    e.reg.stop[0] = 0.01
    t = pd.Timestamp("2026-12-10 " + when)
    e.fe.last_close[0] = 100
    e.x.alloc.ewma_vol[0] = 100000
    e.x.new_day(t)
    assert e.x.submit([0], {0: "BUY"}, e.epoch_min(t) - 2, True)[0]["qty"] == 100
    r = e.step(t, ["AAA"], [100], [101], [low], [100], [40])
    assert r.done[0]["status"] == "partial" and r.done[0]["filled_qty"] == 4
    assert r.orders[0]["side"] == "SELL" and r.orders[0]["qty"] == 4
    assert e.x.reserved == 0 and e.pend[0] == -1
    for delay in (1, 2):
        f, _ = e.x.fill(t + pd.Timedelta(minutes=delay), np.array([True]), np.array([100.]), np.array([100000.]))
        assert len(f) == delay - 1
    assert e.qty[0] == 0 and e.pend[0] == 0


def test_delay_stress_is_actually_slower_than_default():
    assert STRESS["one-bar delay"]["delay_bars"] == ExecConfig().delay_bars + 1
