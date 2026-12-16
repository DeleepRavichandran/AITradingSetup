"""Prior-session trading must work from a cold start without borrowing future outcomes."""
import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

from nseql.screening import edge_check as E
from nseql.screening.execution import ExecConfig


def test_history_requires_independent_days_and_excludes_one_big_win():
    h = E.History()
    for k in range(8):
        h.append(f"2026-01-{k + 1:02d}", np.array([3, 3, 1, 3]), np.array([0.03, 0.60 if k == 0 else -0.01, 0.03, 0.]))
        if k < 7:
            assert h.prior("2026-02-01") == {}
    assert h.prior("2026-02-01") == {0: pytest.approx(0.01)}
    with pytest.raises(ValueError, match="later session"):
        h.prior("2026-01-08")
    for k in range(E.WINDOW):
        h.append(str(pd.Timestamp("2026-02-01") + pd.Timedelta(days=k))[:10], np.zeros(4), np.zeros(4))
    assert not h.prior("2026-05-01")


def test_candidate_has_a_real_path_from_cash_to_a_completed_round_trip():
    t = pd.Timestamp("2026-05-05 10:00")
    e = E.make_engine(E.intraday(["AAA"]), 100_000, ExecConfig(), filtered=True)
    x = e.x
    x.new_day(t)
    e.fe.last_close[0], x.alloc.ewma_vol[0] = 100.0, 1_000_000
    em = e.epoch_min(t)
    group = int(x.group[0])
    for mu in (0, -0.01, 0.000001, float("nan")):
        x.prior = {group: mu}
        assert x.submit([0], {0: "BUY"}, em, True)[0]["status"] == "rejected"
        assert not x.reserved and not x.day_entries
    x.prior = {group: 0.01}
    assert x.submit([0], {0: "BUY"}, em, True)[0]["status"] == "pending"
    def fill(m, price):
        return x.fill(t + pd.Timedelta(minutes=m), np.array([True]), np.array([price]), np.array([1_000_000]))
    assert not fill(1, 100)[0]
    buy = fill(2, 100)[0][0]
    assert buy["qty"] == 100 and buy["charges_paise"] > 1000
    x.prior = {}
    assert x.submit([0], {0: "EXIT"}, em + 2, False, reduce_only=True)[0]["status"] == "pending"
    _, done = fill(4, 102)
    assert done[0]["realized_paise"] == x.cash - 10_000_000 > 0
    assert e.qty[0] == 0 and not x.reserved


def test_losing_configuration_cannot_rely_on_positive_group():
    e = E.make_engine(E.intraday(["AAA"]), 100_000, ExecConfig(), filtered=True)
    e.fe.last_close[0], e.x.alloc.ewma_vol[0] = 100.0, 100_000
    e.x.prior = {int(e.x.group[0]): 0.01}
    for _ in range(10):
        e.x.alloc.record_round_trip(0, -0.005)
    minute = e.epoch_min(pd.Timestamp("2026-03-04 10:00"))
    assert e.x.submit([0], {0: "BUY"}, minute, True)[0]["status"] == "rejected"


def test_smoke_is_labeled_and_cannot_become_a_trading_recommendation(tmp_path, capsys):
    root = tmp_path / "demo"
    assert E.main(["--fixture", "--out", str(root)]) == 0
    report = json.loads((root / "report.json").read_text())
    assert report["kind"].startswith("SYNTHETIC")
    assert report["status"] == "insufficient evidence"
    assert report["sessions"] == 3 and not report["incomplete_days"]
    assert report["accounts"]["control"]["closed"] > 0
    assert report["accounts"]["candidate"]["cash_days"] == 3
    assert report["accounts"]["stress"]["cash_days"] == 3
    assert not (root / "candidate.jsonl").read_text()
    assert all(row["coverage"]["minutes"] == 375 for row in report["daily"])
    assert E.C.sha(json.loads((root / "manifest.json").read_text())) == report["manifest_sha256"]
    with capsys.disabled():
        print("\nSynthetic execution smoke (INR, three sessions, no market inference):", report["accounts"])


def test_ledger_reader_excludes_late_candles_and_never_creates_a_missing_database(tmp_path):
    path = tmp_path / "sample with spaces.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        E._frames_from_ledger(path)
    assert not path.exists()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE events(symbol,ts,open,high,low,close,volume,late)")
    db.executemany("INSERT INTO events VALUES ('AAA',?,100,100,100,100,1000,?)",
                   [("2026-01-01T09:16:00", 0), ("2026-01-01T09:17:00", 1)])
    db.commit()
    db.close()
    before = path.read_bytes()
    assert len(E._frames_from_ledger(path)["AAA"]) == 1
    assert path.read_bytes() == before


def test_outperformance_while_losing_or_while_flat_is_insufficient():
    def result(pnl):
        return dict(opening=100_000, equity=100_000 + pnl, closed=3, wins=0, gains=0, losses=-pnl,
                    slippage=5, charges=5, unfinished=False, buys=3, **{"return": pnl / 100_000})
    row = dict(control=result(-100), candidate=result(-1), stress=result(-5), day="demo",
               coverage={"complete": True})
    r = E.assess([row] * 65, "historical replay")
    assert r["status"] == "insufficient evidence"
    assert "positive net result" in r["failed_checks"] and "above cash" in r["failed_checks"]
    row.update(candidate=result(0))
    assert "above cash" in E.assess([row] * 65, "historical replay")["failed_checks"]


def test_persistent_rise_then_reversal_uses_completed_days_and_books_the_stop(tmp_path, capsys):
    # Made-up deterministic tape. With one symbol and one opening entry per day,
    # the ranked control repeatedly selects a trend family. No scores are injected.
    days = pd.bdate_range("2026-01-05", periods=E.H.WARMUP + E.MIN_TRIPS + 4)
    rows, last = [], 100.0
    for day in days:
        for k in range(1, 376):
            ts = day + pd.Timedelta(minutes=555 + k)
            # Reverse only after the last day's buy has had time to fill.
            move = -0.2 if day == days[-1] and 60 < k <= 85 else 0.02
            close = round(last + move, 2)
            rows.append(dict(ts=ts, open=last, high=max(last, close), low=min(last, close),
                             close=close, volume=100_000))
            last = close
    root = tmp_path / "reversal"
    result = E.evaluate({"SYN000": pd.DataFrame(rows)}, root, str(days[-2].date()), "SYNTHETIC planted trend")
    first, last = result["daily"]
    assert first["prior_bps"] and first["candidate"]["closed"] > 0
    assert first["candidate"]["return"] > 0
    assert last["candidate"]["closed"] > 0 and last["candidate"]["losses"] > 0
    assert result["accounts"]["candidate"]["unfinished_days"] == 0
    assert result["status"] == "insufficient evidence"
    fills = [json.loads(line) for line in (root / "candidate.jsonl").read_text().splitlines()]
    assert sum(f["realized_paise"] for f in fills) == round(100 * result["accounts"]["candidate"]["net_inr"])
    with capsys.disabled():
        print("\nPlanted trend and reversal (mechanics only):",
              [(r["day"], r["candidate"]["closed"], r["candidate"]["gains"], r["candidate"]["losses"])
               for r in result["daily"]])
