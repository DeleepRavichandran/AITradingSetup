"""Carrying a live paper account's money and track record into a new rules version (no fresh start)."""
import json
from datetime import date

import numpy as np
import pandas as pd
import pytest
from nseql.instruments.calendar import TradingCalendar
from nseql.screening.carry import CarryError, apply_evidence, carry_state, find_previous, series
from nseql.screening.execution import PortfolioRules
from nseql.screening.scheduler import MinuteScheduler
from nseql.screening.synthetic import minute_stream, symbols

DAY = "2026-11-16"


def _continuous_scheduler(root, capital):
    # Only the synthetic stocks in these transfer scenarios trade through the close.
    calendar = TradingCalendar(closing_auction_symbols={date(2026, 11, 16): set(), date(2026, 11, 17): set()})
    return MinuteScheduler(root, symbols(8), portfolio=PortfolioRules(capital=capital), calendar=calendar)


@pytest.fixture(scope="module")
def prev(tmp_path_factory):
    base = tmp_path_factory.mktemp("screening")
    root = base / "live_angelone_100000_r2"
    sch = _continuous_scheduler(root, 100_000)
    for ts, bars in minute_stream(8, [DAY], seed=5):
        sch.ingest(bars)
        sch.run_cycle(ts + pd.Timedelta(seconds=6))
    (root / "live.json").write_text(json.dumps({"capital": 100_000, "symbols": symbols(8)}))
    (base / "live_angelone_100000_r2_v11").mkdir()                       # a newer folder that never traded is skipped
    (base / "live_angelone_100000_r2_v11" / "live.json").write_text("{}")
    return base, root, sch


def test_series_and_previous_account(prev):
    base, root, _ = prev
    assert series("live_angelone_100000_r2_v12") == "live_angelone_100000" and series("live_angelone_r2") == "live_angelone"
    assert find_previous(base, "live_angelone_100000_r2_v12") == root
    assert find_previous(base, "live_angelone_r2_v12") is None                                  # another capital series


def test_carries_cash_original_capital_and_evidence(prev):
    _, root, sch = prev
    c = carry_state(root)
    x = sch.engine.x
    assert c["cash_inr"] == pytest.approx(x.cash / 100, abs=0.01) and c["original_capital"] == 100_000
    assert c["round_trips"] == int(x.alloc.ev_n.sum()) > 0                                      # same book the allocator built
    new = MinuteScheduler(root.parent / "new", symbols(8), portfolio=PortfolioRules.live(c["cash_inr"]))
    assert apply_evidence(new, c["evidence"]) == int((x.alloc.ev_n > 0).sum())
    assert np.allclose(new.engine.x.alloc.ev_n, x.alloc.ev_n) and np.allclose(new.engine.x.alloc.ev_sum, x.alloc.ev_sum, atol=1e-9)
    assert new.engine.x.cash == round(c["cash_inr"] * 100)


def test_open_positions_block_the_carry(prev, tmp_path):
    _, root, _ = prev
    import shutil
    import sqlite3
    dst = tmp_path / "held"
    shutil.copytree(root, dst)
    con = sqlite3.connect(dst / "screening.sqlite")
    con.execute("INSERT INTO paper_fills VALUES ('k','o','cfg','AAA','BUY','2026-11-16T10:00:00',5,100.0,0,0)")
    con.commit()
    con.close()
    with pytest.raises(CarryError, match="still holds positions in AAA"):
        carry_state(dst)


def test_three_successive_accounts_keep_all_inherited_evidence(tmp_path):
    """Regression (review 2026-11-24, finding 5): A trades, B continues A and trades, C continues B. C must hold the
    evidence of A's AND B's round trips; the second migration used to keep only B's own ledger."""
    from nseql.screening.carry import save_inherited
    base = tmp_path / "screening"
    days = ["2026-11-16", "2026-11-17"]
    a_root = base / "live_angelone_100000_r2"
    a = _continuous_scheduler(a_root, 100_000)
    for ts, bars in minute_stream(8, days[:1], seed=5):
        a.ingest(bars)
        a.run_cycle(ts + pd.Timedelta(seconds=6))
    (a_root / "live.json").write_text(json.dumps({"capital": 100_000}))
    ca = carry_state(a_root)
    b_root = base / "live_angelone_100000_r2_v11"
    b = _continuous_scheduler(b_root, ca["cash_inr"])
    apply_evidence(b, ca["evidence"])
    save_inherited(b_root, ca)
    (b_root / "live.json").write_text(json.dumps({"capital": 100_000, "original_capital": 100_000}))
    for ts, bars in minute_stream(8, days, seed=5)[375:]:
        b.ingest(bars)
        b.run_cycle(ts + pd.Timedelta(seconds=6))
    cb = carry_state(b_root)
    own_b = int(b.engine.x.alloc.ev_n.sum()) - ca["round_trips"]
    assert own_b > 0 and cb["round_trips"] == ca["round_trips"] + own_b
    c = MinuteScheduler(base / "live_angelone_100000_r2_v12", symbols(8), portfolio=PortfolioRules.live(cb["cash_inr"]))
    apply_evidence(c, cb["evidence"])
    assert np.allclose(c.engine.x.alloc.ev_n, b.engine.x.alloc.ev_n) and np.allclose(c.engine.x.alloc.ev_sum, b.engine.x.alloc.ev_sum, atol=1e-9)


def test_account_migrated_before_the_fix_rebuilds_inherited_evidence(tmp_path):
    """An account created before inherited evidence was stored only names its source in live.json (carried_from)."""
    base = tmp_path / "screening"
    a_root = base / "live_angelone_100000_r2"
    a = _continuous_scheduler(a_root, 100_000)
    for ts, bars in minute_stream(8, ["2026-11-16"], seed=5):
        a.ingest(bars)
        a.run_cycle(ts + pd.Timedelta(seconds=6))
    (a_root / "live.json").write_text(json.dumps({"capital": 100_000}))
    ca = carry_state(a_root)
    b_root = base / "live_angelone_100000_r2_v12"
    b = _continuous_scheduler(b_root, ca["cash_inr"])
    (b_root / "live.json").write_text(json.dumps({"capital": 100_000, "start_cash": ca["cash_inr"], "carried_from": {"from_account": a_root.name}}))
    assert carry_state(b_root)["round_trips"] == ca["round_trips"]      # B never traded; A's record is not lost
