from datetime import date

import pandas as pd
import pytest

from nseql.instruments.calendar import IST, TradingCalendar
from nseql.screening.engine import ScreeningEngine
from nseql.screening.execution import ExecConfig
from nseql.screening.scheduler import MinuteScheduler
from tests.screening.scripted import bar, factory, rules


def scheduler(root, script, *, symbols=("AAA",), swing=(), **kwargs):
    return MinuteScheduler(
        root,
        list(symbols),
        mode="live",
        portfolio=rules(100_000, per_trade_pct=0.1),
        engine_factory=factory([(s, s not in swing) for s in symbols], script),
        **kwargs,
    )


def cycle(sch, when, *, lag=6, volume=10_000):
    ts = pd.Timestamp(when)
    sch.ingest([bar(s, ts, 100.0, volume) for s in sch.reg.symbols])
    return sch.run_cycle(ts + pd.Timedelta(seconds=lag))


def test_slow_poll_marks_new_buy_as_retrospective(tmp_path):
    start = pd.Timestamp("2026-12-03 10:00:06")
    clock = [start]

    class Feed:
        def fetch(self, now):
            clock[0] = start + pd.Timedelta(seconds=70)
            return [bar("AAA", start.floor("min"), 100.0, 10000)]

    sch = scheduler(tmp_path, {"10:00": {0: "BUY"}}, clock=lambda: clock[0], feed=Feed())
    # Store receipts on the same exchange clock used by this deterministic broker.
    from unittest.mock import patch

    with patch("nseql.screening.store.time.time", side_effect=lambda: clock[0].tz_localize(IST).timestamp()):
        sch.run_cycle()
    c = sch.store.db.execute("SELECT mode, decided_at FROM cycles").fetchone()
    assert tuple(c) == ("catch-up", "2026-12-03T10:01:16")
    assert not sch.store.db.execute("SELECT 1 FROM paper_orders").fetchall()


@pytest.mark.parametrize("lag", [0, 6])
def test_buy_waits_for_open_after_submission_even_with_zero_configured_delay(tmp_path, lag):
    sch = scheduler(tmp_path, {"10:00": {0: "BUY"}}, exec_cfg=ExecConfig(delay_bars=0), grace_seconds=0)
    for minute in ("10:00", "10:01", "10:02"):
        cycle(sch, "2026-12-03 " + minute, lag=lag)
    assert sch.store.db.execute("SELECT ts FROM paper_fills").fetchone()[0] == "2026-12-03T10:02:00"
    assert sch.store.decision_record("2026-12-03T10:00:00")["earliest_fill"] == "2026-12-03T10:02:00"


def test_halt_and_catchup_cancel_buy_and_preserve_exit(tmp_path):
    class Kill:
        engaged = False

    kill = Kill()
    sch = scheduler(
        tmp_path,
        {"10:00": {0: "BUY"}, "10:02": {1: "BUY"}, "10:03": {0: "EXIT"}},
        symbols=("AAA", "BBB"),
        kill=kill,
    )
    for minute in ("10:00", "10:01", "10:02"):
        cycle(sch, "2026-12-03 " + minute)
    kill.engaged = True
    cycle(sch, "2026-12-03 10:03", lag=70)
    assert [r["symbol"] for r in sch.store.pending_exits()] == ["AAA"]
    assert (
        sch.store.db.execute("SELECT status FROM paper_orders WHERE symbol='BBB'").fetchone()[0]
        == "cancelled"
    )
    for minute in ("10:04", "10:05", "10:06"):
        cycle(sch, "2026-12-03 " + minute)
    assert [tuple(r) for r in sch.store.db.execute("SELECT symbol,side,ts FROM paper_fills ORDER BY ts")] == [
        ("AAA", "BUY", "2026-12-03T10:02:00"),
        ("AAA", "SELL", "2026-12-03T10:06:00"),
    ]


def test_auction_exit_survives_checkpoint_replay_and_partial_fill(tmp_path):
    script = {"10:00": {0: "BUY", 1: "BUY"}, "15:15": {0: "EXIT", 1: "EXIT"}}
    day = date(2026, 12, 3)
    calendar = TradingCalendar(closing_auction_symbols={day: {"AAA"}})
    sch = scheduler(tmp_path, script, symbols=("AAA", "BBB"), calendar=calendar)
    for minute in ("10:00", "10:01", "10:02"):
        cycle(sch, "2026-12-03 " + minute)
    sch.checkpoint()
    cycle(sch, "2026-12-03 15:15")
    cycle(sch, "2026-12-03 15:21")
    pending = sch.store.pending_exits()
    assert len(pending) == 1 and pending[0]["symbol"] == "AAA"
    assert (
        sch.store.db.execute("SELECT ts FROM paper_fills WHERE side='SELL' AND symbol='BBB'")
        .fetchone()[0]
        .endswith("15:21:00")
    )
    sch.store.db.close()
    # Cold-start status reads the durable order even before replay. A revised roster does
    # not change the previously committed fill decision when rebuilding from the checkpoint.
    restored = scheduler(
        tmp_path,
        script,
        symbols=("AAA", "BBB"),
        calendar=TradingCalendar(closing_auction_symbols={day: set()}),
    )
    assert restored.status()["pending_exits"] == pending
    cycle(restored, "2026-12-04 09:16", volume=10)
    assert restored.store.pending_exits()[0]["remaining_qty"] == pending[0]["remaining_qty"] - 1
    cycle(restored, "2026-12-04 09:17")
    assert not restored.store.pending_exits()
    assert [
        r[0]
        for r in restored.store.db.execute(
            "SELECT ts FROM paper_fills WHERE side='SELL' AND symbol='AAA' ORDER BY ts"
        )
    ] == ["2026-12-04T09:16:00", "2026-12-04T09:17:00"]


@pytest.mark.parametrize(
    "day,expected", [("2026-07-31", None), ("2026-08-03", set()), ("2026-12-04", set()), ("2026-12-07", None)]
)
def test_transition_requires_a_dated_roster_only_in_the_original_auction_regime(day, expected):
    cal = TradingCalendar()
    assert cal.paper_continuous_symbols(pd.Timestamp(day + " 15:15"), ["AAA"]) is None
    assert cal.paper_continuous_symbols(pd.Timestamp(day + " 15:16"), ["AAA"]) == expected


def test_missed_square_off_uses_next_sessions_first_observation(tmp_path):
    sch = scheduler(tmp_path, {"10:00": {0: "BUY", 1: "BUY"}}, symbols=("AAA", "BBB"), swing=("BBB",))
    for minute in ("10:00", "10:01", "10:02"):
        cycle(sch, "2026-12-02 " + minute)
    sch.engine.step = ScreeningEngine.step.__get__(sch.engine)
    cycle(sch, "2026-12-03 09:16")
    assert [(r["symbol"], r["decided_at"]) for r in sch.store.pending_exits()] == [
        ("AAA", "2026-12-03T09:16:00")
    ]
    assert not sch.store.db.execute("SELECT 1 FROM paper_fills WHERE side='SELL'").fetchall()


def test_unfilled_buy_cannot_cross_the_session_boundary(tmp_path):
    sch = scheduler(tmp_path, {"10:00": {0: "BUY", 1: "BUY"}}, symbols=("AAA", "BBB"), swing=("BBB",))
    cycle(sch, "2026-12-02 10:00")
    cycle(sch, "2026-12-03 09:16")
    assert (
        sch.store.db.execute("SELECT status FROM paper_orders WHERE symbol='AAA'").fetchone()[0]
        == "cancelled"
    )
    assert [r[0] for r in sch.store.db.execute("SELECT symbol FROM paper_fills")] == ["BBB"]


def test_pre_upgrade_auction_fill_stays_booked_during_recovery(tmp_path):
    script = {"10:00": {0: "BUY"}, "15:15": {0: "EXIT"}}
    day = date(2026, 12, 3)
    sch = scheduler(tmp_path, script, calendar=TradingCalendar(closing_auction_symbols={day: set()}))
    for minute in ("10:00", "10:01", "10:02"):
        cycle(sch, "2026-12-03 " + minute)
    sch.checkpoint()
    cycle(sch, "2026-12-03 15:15")
    cycle(sch, "2026-12-03 15:21")
    old_fills = [tuple(r) for r in sch.store.db.execute("SELECT * FROM paper_fills ORDER BY ts")]
    # Emulate the null columns supplied by migration of a committed 2.1 ledger.
    sch.store.db.execute("UPDATE cycles SET paper_killed=NULL, paper_continuous=NULL")
    sch.store.db.close()
    restored = scheduler(tmp_path, script)
    cycle(restored, "2026-12-04 09:16")
    assert int(restored.engine.qty.sum()) == 0
    assert [tuple(r) for r in restored.store.db.execute("SELECT * FROM paper_fills ORDER BY ts")] == old_fills
