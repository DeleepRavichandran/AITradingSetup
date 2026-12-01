"""P0 market-data integrity (2026-11-30 Angel One incident): raw provider answers are kept and linked, nothing received is
dropped without a record, quarantine survives restarts, reconciliation records disagreements without changing data,
and an open position with no trusted price is reported to the operator (never a fabricated exit)."""
import pandas as pd

from nseql.notify import alerts as A
from nseql.screening.feeds import BrokerMinutePoller
from nseql.screening.reconcile import compare, reconcile_day
from nseql.screening.store import ScreeningStore
from tests.screening.scripted import bar
from tests.screening.test_core_defects import T, factory, rules
from nseql.screening.scheduler import MinuteScheduler

RAW = [["2026-11-30T15:20:00+05:30", 498.4, 498.4, 498.05, 498.05, 7304848]]       # the real 15:21 KOTAKBANK answer shape


class FakeApi:
    def __init__(self, rows):
        self.rows, self.last_raw = rows, None

    def candles(self, token, interval, start, end):
        from nseql.data.adapters.angelone import AngelHistorical
        self.last_raw = self.rows
        return AngelHistorical.parse(self.rows, "1m")


class BrokenApi:
    last_raw = None

    def candles(self, token, interval, start, end):
        raise RuntimeError("HTTP 403: Access denied because of exceeding access rate")


def test_raw_provider_answers_are_kept_and_every_candle_links_to_its_source(tmp_path):
    api = FakeApi(RAW)
    p = BrokerMinutePoller([{"symbol": "KOTAKBANK", "token": "1922"}], lambda: api)
    bars = p.fetch(pd.Timestamp("2026-11-30 15:21:30"))
    assert len(bars) == 1 and bars[0]["ts"] == pd.Timestamp("2026-11-30 15:21")
    st = ScreeningStore(tmp_path / "s.sqlite")
    assert st.add_raw(p.drain_raw()) == 1 and p.raw_log == []
    link = st.raw_for("KOTAKBANK", "2026-11-30T15:21:00")
    assert len(link) == 1 and link[0]["provider_ts"] == "2026-11-30T15:20:00+05:30" and link[0]["volume"] == 7304848
    assert link[0]["provider"] == "angelone" and len(link[0]["payload_sha256"]) == 64
    # a refused request is kept as evidence too (no invented candles)
    p2 = BrokerMinutePoller([{"symbol": "KOTAKBANK", "token": "1922"}], lambda: BrokenApi())
    assert p2.fetch(pd.Timestamp("2026-11-30 15:22:30")) == []
    st.add_raw(p2.drain_raw())
    r = st.db.execute("SELECT status, error, payload FROM raw_payloads ORDER BY id DESC LIMIT 1").fetchone()
    assert r[0] == "error" and "exceeding access rate" in r[1] and r[2] is None
    # an unexpected answer shape is recorded, not silently dropped
    st.add_raw([{"symbol": "KOTAKBANK", "rows": [["2026-11-30T15:21:00+05:30", 1.0]], "status": "ok"}])
    assert st.db.execute("SELECT row_sha FROM raw_candles WHERE ts IS NULL").fetchone()[0].startswith("schema")


def test_out_of_session_bars_are_quarantined_with_a_reason_and_quarantine_survives_restart(tmp_path):
    sch = MinuteScheduler(tmp_path / "acct", ["AAA"], mode="live", engine_factory=factory([("AAA", True)], {}),
                          portfolio=rules(100_000))
    out = sch.ingest([bar("AAA", T("09:16"), 100.0), bar("AAA", pd.Timestamp("2026-11-17T09:05:00"), 100.0),
                      bar("AAA", pd.Timestamp("2026-11-17T15:45:00"), 100.0)])
    assert out["accepted"] == 1 and out["outside_session"] == 2
    q = sch.store.db.execute("SELECT COUNT(*), MIN(reason) FROM event_quarantine").fetchone()
    assert q[0] == 2 and q[1].startswith("outside the 09:16-15:30")
    again = ScreeningStore(tmp_path / "acct" / "screening.sqlite")                      # restart: the record is still there
    assert again.db.execute("SELECT COUNT(*) FROM event_quarantine").fetchone()[0] == 2


def test_reconciliation_records_disagreements_and_never_changes_the_candles(tmp_path):
    st = ScreeningStore(tmp_path / "s.sqlite")
    day = "2026-11-30"
    mins = [bar("KOTAKBANK", pd.Timestamp(f"{day}T09:16") + pd.Timedelta(minutes=k), 513.0, 60_000) for k in range(300)]
    st.add_events(mins, processed_upto=None, source="t")
    st.add_events([bar("KOTAKBANK", pd.Timestamp(f"{day}T15:21"), 498.05, 7_304_848)], processed_upto=None, source="t")   # refused
    before = st.db.execute("SELECT COUNT(*), SUM(close) FROM events").fetchone()
    ref = {"KOTAKBANK": {"open": 513.0, "high": 515.0, "low": 507.5, "close": 511.55, "volume": 9_443_215},
           "SBIN": {"open": 1140, "high": 1150, "low": 1135, "close": 1164.5, "volume": 4_559_640}}
    res = reconcile_day(st, day, ref, source="Angel One daily candle (same provider)", independent=False)
    rows = [tuple(r) for r in st.db.execute("SELECT symbol, field, independent FROM discrepancies")]
    assert res["discrepancies"] == len(rows) and ("SBIN", "minutes", 0) in rows
    assert {("KOTAKBANK", "volume", 0), ("KOTAKBANK", "low", 0)} <= set(rows)
    assert st.db.execute("SELECT COUNT(*), SUM(close) FROM events").fetchone() == before        # nothing corrected or overwritten
    # agreeing data gives no discrepancy; the independent flag is kept as given
    same = compare({"X": {"open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 100, "minutes": 375, "last_ts": "x"}},
                   {"X": {"open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 101}}, day=day, source="bhavcopy", independent=True)
    assert same == []


def test_open_position_without_a_trusted_price_is_reported_not_sold(tmp_path):
    base = {"day": "2026-11-30", "now": "2026-11-30T15:25:00", "market_open": True, "fills": [], "entries_today": 10,
            "entries_allowed": 10, "halted_today": False, "kill_switch": False, "last_processed": "2026-11-30T15:24:00",
            "premarket": None, "summary": None, "rca": None,
            "unresolved": [{"symbol": "SBIN", "last_good": "2026-11-30T15:15:00", "exit_waiting_since": "2026-11-30T15:15:00"},
                           {"symbol": "ITC", "last_good": "2026-11-30T15:24:00", "exit_waiting_since": None}]}
    ev = A.events(base, {"sent": {"cap:2026-11-30": "2026-11-30"}})
    texts = [t for _, _, t in ev]
    assert len(texts) == 1 and texts[0].startswith("⚠️ SBIN: position open but no trusted price for 10 minutes")
    assert "exit has been waiting since 15:15" in texts[0] and "nothing has been sold" in texts[0]
