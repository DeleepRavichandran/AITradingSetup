"""Telegram alerts: outbound only, no token leaks, no duplicate or invented alerts."""
import json

import httpx

from nseql.notify import alerts as A
from nseql.notify.telegram import Notifiers, TelegramNotifier
from nseql.notify.whatsapp import WhatsAppNotifier

TOKEN = "123456:SECRET-token-value"


def test_telegram_sends_to_every_chat_and_never_exposes_the_token():
    calls = []

    def ok(req):
        calls.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"ok": True})
    n = TelegramNotifier(TOKEN, ["111", "222"], transport=httpx.MockTransport(ok))
    assert n.send("fill", "hello") is True
    assert [c[1]["chat_id"] for c in calls] == ["111", "222"] and calls[0][1]["text"] == "hello"
    assert calls[0][0].endswith("/sendMessage")

    bad = TelegramNotifier(TOKEN, ["1"], transport=httpx.MockTransport(lambda r: httpx.Response(401, text=f"bad {TOKEN}")))
    assert bad.send("x", "y") is False
    assert TOKEN not in json.dumps(bad.status()) and "<token>" in bad.log[-1]["detail"]

    def boom(req):
        raise httpx.ConnectError(f"cannot reach {req.url}")
    down = TelegramNotifier(TOKEN, ["1"], transport=httpx.MockTransport(boom))
    assert down.send("x", "y") is False and TOKEN not in json.dumps(down.status())


def test_not_configured_sends_nothing_and_env_parsing():
    assert TelegramNotifier().send("x", "y") is False and TelegramNotifier().status()["status"] == "not configured"
    e = TelegramNotifier.from_env({"TELEGRAM_BOT_TOKEN": " t ", "TELEGRAM_CHAT_ID": "1, -100200"})
    assert e.configured and e.token == "t" and e.chat_ids == ["1", "-100200"]


def test_notifiers_fan_out_only_to_configured_channels():
    sent = []
    tg = TelegramNotifier(TOKEN, ["1"], transport=httpx.MockTransport(lambda r: sent.append(1) or httpx.Response(200)))
    both = Notifiers({"telegram": tg, "whatsapp": WhatsAppNotifier()})
    assert both.configured and both.send("e", "t") is True and sent == [1]
    assert both.status()["channels"]["whatsapp"]["configured"] is False
    assert Notifiers({"telegram": TelegramNotifier(), "whatsapp": WhatsAppNotifier()}).send("e", "t") is False


def view(**kw):
    v = {"day": "2026-11-30", "now": "2026-11-30T10:20:00", "market_open": True, "fills": [], "entries_today": 2,
         "entries_allowed": 10, "halted_today": False, "kill_switch": False, "last_processed": "2026-11-30T10:19:00",
         "premarket": None, "summary": None, "rca": None}
    v.update(kw)
    return v


BUY = {"key": "f1", "side": "BUY", "symbol": "ITC", "qty": 31, "price": 308.6, "charges_inr": 4.02, "strategy": "Previous-day high breakout",
       "realized_inr": None}
SELL = {"key": "f2", "side": "SELL", "symbol": "ITC", "qty": 31, "price": 307.2, "charges_inr": 6.1, "strategy": "Previous-day high breakout",
        "realized_inr": -53.52}


def run(tmp_path, v, ok=True, cats=None):
    out = []
    store = A.AlertState(tmp_path / "alerts_state.json")
    A.step(v, store, lambda e, t: out.append((e, t)) or ok, cats)
    return out


def test_first_start_primes_silently_then_sends_only_new_events_once(tmp_path):
    first = run(tmp_path, view(fills=[BUY]))
    assert len(first) == 1 and first[0][0] == "alerts"                 # one "alerts are on" note, not the old fill
    nxt = run(tmp_path, view(fills=[BUY, SELL]))
    assert len(nxt) == 1 and "SELL ITC ×31 at ₹307.20" in nxt[0][1] and "Booked −₹53.52" in nxt[0][1]
    assert run(tmp_path, view(fills=[BUY, SELL])) == []                # restart / next pass: no duplicate


def test_failed_send_is_retried_not_lost(tmp_path):
    run(tmp_path, view())
    assert len(run(tmp_path, view(fills=[BUY]), ok=False)) == 1
    again = run(tmp_path, view(fills=[BUY]))
    assert len(again) == 1 and again[0][1].startswith("🟢 BUY ITC ×31 at ₹308.60")
    assert run(tmp_path, view(fills=[BUY])) == []


def test_limits_kill_switch_and_categories(tmp_path):
    run(tmp_path, view())
    texts = [t for _, t in run(tmp_path, view(entries_today=10, halted_today=True, kill_switch=True))]
    assert any("Daily buy limit reached (10/10)" in t for t in texts)
    assert any("Daily loss limit hit" in t for t in texts) and any("Kill switch engaged" in t for t in texts)
    assert run(tmp_path, view(entries_today=10, halted_today=True, kill_switch=True)) == []
    assert A.categories("fills, health, nonsense") == {"fills", "health"} and A.categories("") == set(A.CATEGORIES)
    assert A.events(view(fills=[BUY]), {"sent": {}}, {"health"}) == []


def test_stall_alert_once_per_episode_then_recovery(tmp_path):
    run(tmp_path, view())
    stalled = view(now="2026-11-30T10:30:00", last_processed="2026-11-30T10:19:00")
    s = run(tmp_path, stalled)
    assert len(s) == 1 and "11 minutes" in s[0][1]
    assert run(tmp_path, view(now="2026-11-30T10:40:00", last_processed="2026-11-30T10:19:00")) == []   # same episode
    r = run(tmp_path, view(now="2026-11-30T10:41:00", last_processed="2026-11-30T10:40:00"))
    assert len(r) == 1 and "processing candles again" in r[0][1]
    assert run(tmp_path, view(now="2026-11-30T15:45:00", market_open=False, last_processed="2026-11-30T15:29:00")) == []


def test_summary_only_after_the_close_and_premarket_and_rca(tmp_path):
    run(tmp_path, view())
    summ = {"equity": 96569.0, "pnl_today": 43.58, "since_start": -3431.0, "buys": 10, "sells": 4, "realised": -141.66,
            "charges": 61.97, "open_positions": 6}
    assert run(tmp_path, view(summary=summ)) == []                      # 10:20: too early
    out = run(tmp_path, view(now="2026-11-30T15:36:00", market_open=False, summary=summ,
                             premarket={"selected": ["ITC", "SBIN"], "late": False}, rca="Trades: 14"))
    t = "\n".join(x for _, x in out)
    assert "10 buys · 4 sells · booked −₹141.66 · charges ₹61.97" in t and "today +₹43.58" in t
    assert "Pre-market shadow picks for 2026-11-30 (recorded, not traded): ITC, SBIN" in t and "📝 RCA 2026-11-30\nTrades: 14" in t


def test_rca_excerpt_is_bounded():
    text = "# RCA\n" + "\n".join(f"line {i}" for i in range(40))
    ex = A.rca_excerpt(text)
    assert "# RCA" not in ex and ex.count("\n") <= 15 and ex.endswith("(full RCA on the dashboard)")


def test_alerts_are_outbound_only():
    import inspect
    from nseql.notify import telegram
    src = inspect.getsource(telegram) + inspect.getsource(A)
    assert "getUpdates" not in src and "setWebhook" not in src
