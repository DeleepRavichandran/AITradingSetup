"""Screening API: replay job, paginated and filtered lists, read-only viewer, reopening after a restart."""
import os
import time

import pytest
from fastapi.testclient import TestClient

TOKEN = "screening-api-test-operator-token-1"
VIEWER = "screening-api-test-viewer-token-123"


@pytest.fixture
def boot(data_dir, tmp_path):
    from nseql import config
    keys = ("NSEQL_DATA_DIR", "NSEQL_EXPERIMENTS_DIR", "NSEQL_AUTO_FIXTURE", "NSEQL_API_TOKEN", "NSEQL_VIEWER_TOKEN", "NSEQL_SCHEDULER")
    saved = {k: os.environ.get(k) for k in keys}

    def start(token=TOKEN):
        os.environ.update({"NSEQL_DATA_DIR": str(data_dir), "NSEQL_EXPERIMENTS_DIR": str(tmp_path / "exp"), "NSEQL_AUTO_FIXTURE": "false",
                           "NSEQL_API_TOKEN": TOKEN, "NSEQL_VIEWER_TOKEN": VIEWER})
        os.environ.pop("NSEQL_SCHEDULER", None)
        config.get_settings.cache_clear()
        from nseql.api.main import create_app
        return TestClient(create_app(), headers={"Authorization": f"Bearer {token}"})
    yield start
    for k, v in saved.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    config.get_settings.cache_clear()


def _wait(c, jid):
    for _ in range(600):
        j = c.get(f"/api/jobs/{jid}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.2)
    raise AssertionError("replay job did not finish")


def test_replay_lists_filters_and_restart(boot):
    c = boot()
    assert c.get("/api/screening/status").json()["started"] is False
    assert c.get("/api/screening/signals").status_code == 404
    j = _wait(c, c.post("/api/screening/replay", json={"sessions": 5}).json()["id"])
    assert j["status"] == "done", j
    st = c.get("/api/screening/status").json()
    assert st["started"] and st["registered"] == 612 and st["live_trading"] is False and "replay" in st["feed"]
    sm = c.get("/api/screening/summary").json()
    assert set(sm["horizons"]) == {"intraday", "swing"} and sm["horizons"]["intraday"]["open_positions"] == 0
    page1 = c.get("/api/screening/signals?limit=20&offset=0").json()
    page2 = c.get("/api/screening/signals?limit=20&offset=20").json()
    assert page1["total"] == st["signals"] > 40 and len(page1["rows"]) == 20
    assert not {(r["config_id"], r["bar_ts"]) for r in page1["rows"]} & {(r["config_id"], r["bar_ts"]) for r in page2["rows"]}
    ex = c.get("/api/screening/signals?horizon=intraday&decision=EXIT&limit=500").json()
    assert 0 < ex["total"] < page1["total"] and all(r["horizon"] == "intraday" and r["decision"] == "EXIT" for r in ex["rows"])
    assert c.get("/api/screening/configs?horizon=swing&limit=1").json()["total"] == 2 * 30 * 3          # 30 rules run on the daily timeframe, 3 stops
    cf = c.get("/api/screening/configs?horizon=intraday&family=rsi&limit=5").json()
    assert cf["total"] == 2 * 3 * 9 * 2 and all(r["family"] == "rsi" and r["horizon"] == "intraday" for r in cf["rows"])
    assert c.get("/api/screening/orders?status=filled&limit=5").json()["total"] > 0
    assert c.get("/api/screening/cycles?limit=3").json()["total"] == 1875
    pos = c.get("/api/screening/positions").json()
    assert pos["total_value_inr"] == round(sum(r["value_inr"] for r in pos["rows"]), 2) and all(r["qty"] > 0 for r in pos["rows"])
    pf = c.get("/api/screening/portfolio").json()
    assert len(pos["rows"]) == pf["open_positions"]
    td = c.get("/api/today").json()
    assert td["started"] and td["account"]["starting_capital"] == 1_000_000 and len(td["holdings"]) == pf["open_positions"]
    assert td["bot"]["state"] in ("ok", "waiting", "off", "stale") and all(t["action"] in ("Bought", "Sold") for t in td["recent_trades"])
    ch = td["charts"]
    assert ch["rules_version"] == "1.0" and len(ch["most_active"]) <= 5 and all(m["trades"] > 0 for m in ch["most_active"])
    assert all(x["value"] > 0 for x in ch["limited"])
    assert pf["shared_capital"] and pf["mode"] == "realistic" and pf["cash_inr"] - pf["reserved_inr"] >= 0
    buys = c.get("/api/screening/signals?decision=BUY&limit=1").json()["total"]
    assert sum(pf["refused_signals"].values()) + c.get("/api/screening/orders?side=BUY&limit=1").json()["total"] == buys
    from datetime import datetime as _dt
    last_fill = c.get("/api/screening/fills?limit=1").json()["rows"][0]["ts"]
    av = c.app.state.alert_view(_dt.fromisoformat(last_fill[:19]))          # Telegram alert view on the replay's last trading day
    assert av["day"] == last_fill[:10] and av["fills"] and all(f["side"] in ("BUY", "SELL") and f["qty"] > 0 for f in av["fills"])
    assert av["summary"]["buys"] + av["summary"]["sells"] == len(av["fills"]) and av["last_processed"]
    assert all(f["realized_inr"] is not None for f in av["fills"] if f["side"] == "SELL")
    fl = c.get("/api/screening/fills?limit=5").json()
    assert fl["total"] >= c.get("/api/screening/orders?status=filled").json()["total"]
    ov = c.get("/api/screening/overview").json()
    assert ov["data_source"]["kind"] == "synthetic_replay" and ov["configurations"]["registered"] == 612
    assert ov["configurations"]["qualified"] + ov["configurations"]["unverified"] == 612
    assert ov["cycles"]["by_status"].get("processed", 0) > 0 and ov["cycles"]["latency_ms"]["p99"] > 0
    assert sum(ov["signals"]["buy_allocation"].values()) == buys and set(ov["signals"]["buy_allocation"]) <= {"accepted", "rejected", "deferred"}
    assert ov["capital"]["starting_capital_inr"] == 1_000_000 and ov["paper_performance"]["note"].startswith("simulated fills on Replay of SYNTHETIC")
    assert ov["learning_brain"]["verdict"] in ("out-of-sample improvement shown", "no reliable out-of-sample improvement yet", "not benchmarked yet", "unavailable")
    rd = {m["module"]: m for m in c.get("/api/readiness").json()["modules"]}
    assert rd["Live order routing"]["status"] == "disabled" and rd["Angel One adapter"]["status"] in ("not configured", "unverified")
    assert rd["Market data"]["status"] == "ready" and "SYNTHETIC" in rd["Market data"]["detail"]
    assert rd["Telegram alerts"]["status"] == "not configured" and "TELEGRAM_BOT_TOKEN" in rd["Telegram alerts"]["detail"]
    acc = c.get("/api/screening/signals?decision=BUY&alloc_status=accepted&limit=5").json()
    assert acc["total"] == ov["signals"]["buy_allocation"].get("accepted", 0) and all(r["alloc_reason"] for r in acc["rows"])
    # read-only viewer can look but cannot start a replay
    v = boot(VIEWER)
    assert v.get("/api/screening/summary").status_code == 200 and v.post("/api/screening/replay", json={}).status_code == 403
    # a restart reopens the run from its checkpoint, with nothing lost or duplicated
    c2 = boot()
    st2 = c2.get("/api/screening/status").json()
    assert st2["started"] and st2["signals"] == st["signals"] and st2["watermark"] == st["watermark"]
    assert st2["recovery"]["checkpoint"] == st["watermark"]
    assert st["data_source"]["kind"] == "synthetic_replay" and st2["data_source"]["kind"] == "synthetic_replay"   # not "none" after a restart
    b = c2.get("/api/brokers").json()["market_data"]
    assert {"Angel One 1-minute polling (screening loop)": "UNVERIFIED"}.items() <= {m["name"]: m["status"] for m in b}.items()


def test_a_run_saved_with_another_strategy_list_is_reported_not_crashing(boot, tmp_path):
    import json
    c = boot()
    j = _wait(c, c.post("/api/screening/replay", json={"sessions": 1}).json()["id"])
    assert j["status"] == "done", j
    meta = tmp_path / "exp" / "screening" / "current.json"
    m = json.loads(meta.read_text())
    m["configs"] = 10                                                    # reopening now builds a different registry
    meta.write_text(json.dumps(m))
    c2 = boot()
    st = c2.get("/api/screening/status").json()
    assert st["started"] is False and "older strategy list" in st["outdated_run"]
    assert c2.get("/api/command-center").status_code == 200 and c2.get("/api/universe/summary").status_code == 404


def test_replay_needs_minute_bars(boot):
    c = boot()
    r = c.post("/api/screening/replay", json={"dataset_id": "nope"})
    assert r.status_code in (400, 404)


def test_ledger_drill_down_filters_match_the_session_counts(boot):
    """Mission Control / My Trading counts open the ledger with day, status and reason filters; the filtered ledger must
    contain exactly the rows the count describes."""
    from nseql.screening.metrics import reason_category
    c = boot()
    j = _wait(c, c.post("/api/screening/replay", json={"sessions": 2, "configs": 300}).json()["id"])
    assert j["status"] == "done", j
    days = sorted({r["bar_ts"][:10] for r in c.get("/api/screening/signals?decision=BUY&limit=500").json()["rows"]})
    day = days[-1]
    rows = c.get(f"/api/screening/signals?decision=BUY&day={day}&limit=500").json()
    assert rows["total"] > 0 and all(r["bar_ts"].startswith(day) for r in rows["rows"])
    rej = [r for r in rows["rows"] if r["alloc_status"] == "rejected"]
    if rej:
        cat = reason_category(rej[0]["alloc_reason"])
        f = c.get("/api/screening/signals", params={"decision": "BUY", "day": day, "status": "rejected", "alloc_status": "rejected",
                                                    "reason": cat, "limit": 500}).json()
        all_rej = c.get(f"/api/screening/signals?decision=BUY&day={day}&alloc_status=rejected&limit=1").json()["total"]
        assert 0 < f["total"] <= all_rej and all(reason_category(r["alloc_reason"]) == cat and r["bar_ts"].startswith(day) for r in f["rows"])
    assert c.get("/api/screening/signals?day=2026/11/23").status_code == 400
    assert c.get("/api/screening/signals?reason=nonsense").status_code == 400
    w = c.get(f"/api/screening/signals?decision=BUY&day={day}&warmup=exclude&limit=500").json()
    assert all(not (r["alloc_reason"] or "").startswith("warm-up") for r in w["rows"])
    o = c.get(f"/api/screening/orders?day={day}&limit=500").json()
    assert all(r["decided_at"].startswith(day) for r in o["rows"])


def test_daily_review_endpoints(boot, tmp_path):
    """Lists closed sessions of live accounts, serves a saved review, queues a run; refuses unknown accounts and days."""
    import json as _j

    import pandas as pd
    from nseql.screening.daily_review import review_dir
    from nseql.screening.execution import PortfolioRules
    from nseql.screening.scheduler import MinuteScheduler
    from nseql.screening.synthetic import minute_stream, symbols
    exp = tmp_path / "exp"
    acct = exp / "screening" / "live_x"
    sch = MinuteScheduler(acct, symbols(3), portfolio=PortfolioRules(capital=100_000), live_from="2026-11-16T09:16:00")
    sch.verbose = False
    for ts, bars in minute_stream(3, ["2026-11-16"], seed=2):
        sch.ingest(bars)
        sch.run_cycle(ts + pd.Timedelta(seconds=6))
    sch.store.db.commit()
    (acct / "live.json").write_text(_j.dumps({"live_from": "2026-11-16T09:16:00", "symbols": symbols(3), "capital": 100_000}))
    out = review_dir(exp, "live_x", "2026-11-16")
    out.mkdir(parents=True)
    (out / "status.json").write_text(_j.dumps({"state": "done", "steps": {}}))
    (out / "review.json").write_text(_j.dumps({"headline": ["The bot closed 3 round trips"], "caution": "One day is one sample."}))
    c = boot()
    lst = c.get("/api/review").json()
    assert lst["sessions"] == [{"account": "live_x", "day": "2026-11-16", "state": "done"}]
    r = c.get("/api/review/live_x/2026-11-16").json()
    assert r["state"] == "done" and r["review"]["headline"] == ["The bot closed 3 round trips"]
    assert c.get("/api/review/live_x/2026-11-17").json()["review"] is None
    assert c.get("/api/review/..%2Fx/2026-11-16").status_code in (400, 404)
    assert c.post("/api/review/run", json={"account": "nope", "day": "2026-11-16"}).status_code == 404
    assert c.post("/api/review/run", json={"account": "live_x", "day": "2026-11-20"}).status_code == 400
    assert c.post("/api/review/run", json={"account": "live_x", "day": "2026-11-16"}).json()["result"] == "done"
