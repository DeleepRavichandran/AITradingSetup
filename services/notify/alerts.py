"""Trading alerts for Telegram (or any notifier): decides WHAT to send from a read-only view of the paper account.

Design:
- `events(view, state)` is a pure function: it compares the current view with what was already sent and returns the
  new messages. The API builds the view from the store's read-only connection, so alerts never touch trading.
- Every message has a key (e.g. the fill key). Sent keys are kept in experiments/alerts_state.json, so a restart
  never sends the same alert twice.
- On the very first start, everything that already happened is marked as sent without sending it (no flood).
- Messages report only what the store recorded. Nothing is estimated or invented.

Categories (TELEGRAM_ALERTS, comma separated; default all):
    fills      every paper buy and sell
    limits     daily buy limit reached, daily loss limit hit, kill switch engaged
    health     bot stopped processing candles during market hours, and when it recovers
    premarket  the pre-market shadow selection (not traded)
    summary    end-of-day summary after the close
    rca        the daily RCA once the review has written it
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

CATEGORIES = ("fills", "limits", "health", "premarket", "summary", "rca")
STALL_MINUTES = 5
SUMMARY_AFTER = "15:35"
KEEP_DAYS = 7


def inr(v: float, signed: bool = False) -> str:
    s = f"₹{abs(v):,.2f}"
    if signed:
        return ("+" if v > 0 else "−" if v < 0 else "") + s
    return ("−" if v < 0 else "") + s


def categories(env_value: str | None) -> set[str]:
    if not env_value or not env_value.strip():
        return set(CATEGORIES)
    return {c.strip().lower() for c in env_value.split(",") if c.strip().lower() in CATEGORIES}


def _fill_text(f: dict) -> str:
    if f["side"] == "BUY":
        return (f"🟢 BUY {f['symbol']} ×{f['qty']} at {inr(f['price'])}\n"
                f"{f.get('strategy') or 'strategy'} · charges {inr(f.get('charges_inr') or 0)} · paper")
    pnl = f.get("realized_inr")
    return (f"🔴 SELL {f['symbol']} ×{f['qty']} at {inr(f['price'])}\n"
            + (f"Booked {inr(pnl, signed=True)}" if pnl is not None else "Booked P&L not recorded")
            + f" · charges {inr(f.get('charges_inr') or 0)} · {f.get('strategy') or 'strategy'} · paper")


def _minutes_between(a: str, b: str) -> float:
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60


def events(view: dict, state: dict, cats: set[str] | None = None) -> list[tuple[str, str, str]]:
    """New (key, event, text) messages for this view. `state["sent"]` maps key -> day; `state` is updated by `commit`."""
    cats = set(CATEGORIES) if cats is None else cats
    sent, day, out = state.get("sent", {}), view["day"], []

    def add(cat, key, event, text):
        if cat in cats and key not in sent:
            out.append((key, event, text))

    for f in view.get("fills", []):
        add("fills", f"fill:{f['key']}", "fill", _fill_text(f))

    n, cap = view.get("entries_today"), view.get("entries_allowed")
    if cap and n is not None and n >= cap:
        add("limits", f"cap:{day}", "limit", f"⚠️ Daily buy limit reached ({n}/{cap}). Only sells from now on today.")
    if view.get("halted_today"):
        add("limits", f"halt:{day}", "limit", "⛔ Daily loss limit hit. No new buys today; open positions can still exit.")
    if view.get("kill_switch"):
        add("limits", f"kill:{day}", "limit", "⛔ Kill switch engaged. No new buys until an operator clears it.")

    last, now = view.get("last_processed"), view.get("now")
    if view.get("market_open") and last and now:
        lag = _minutes_between(last, now)
        stall = state.get("open_stall")
        if lag > STALL_MINUTES and not stall:
            add("health", f"stall:{day}:{last}", "health",
                f"🟠 Bot has not processed a candle for {int(lag)} minutes (last {last[11:16]} IST). Check the laptop and the feed.")
        elif lag <= STALL_MINUTES and stall:
            add("health", f"recover:{stall}", "health", f"✅ Bot is processing candles again (last {last[11:16]} IST).")

    for u in view.get("unresolved", []) if view.get("market_open") and now else []:
        lg = u.get("last_good")
        gap = _minutes_between(lg, now) if lg else None
        if gap is None or gap > STALL_MINUTES:
            add("health", f"unresolved:{day}:{u['symbol']}:{lg}", "health",
                f"⚠️ {u['symbol']}: position open but no trusted price "
                + (f"for {int(gap)} minutes (last good candle {lg[11:16]} IST)" if gap is not None else "today")
                + (f". An exit has been waiting since {u['exit_waiting_since'][11:16]}" if u.get("exit_waiting_since") else "")
                + ". Its stop or exit cannot run until a trusted candle arrives; nothing has been sold.")

    pm = view.get("premarket")
    if pm and pm.get("selected"):
        add("premarket", f"pm:{day}", "premarket",
            f"🌅 Pre-market shadow picks for {day} (recorded, not traded): {', '.join(pm['selected'])}"
            + (" — chosen after the open, so not evidence." if pm.get("late") else ""))

    s = view.get("summary")
    if s and now and now[11:16] >= SUMMARY_AFTER:
        add("summary", f"eod:{day}", "summary",
            f"📊 {day} close (paper)\n"
            f"Account {inr(s['equity'])} · today {inr(s['pnl_today'], signed=True)} · since start {inr(s['since_start'], signed=True)}\n"
            f"{s['buys']} buys · {s['sells']} sells · booked {inr(s['realised'], signed=True)} · charges {inr(s['charges'])}\n"
            f"{s['open_positions']} positions still open")

    rca = view.get("rca")
    if rca:
        add("rca", f"rca:{day}", "rca", f"📝 RCA {day}\n{rca}")
    return out


def commit(state: dict, view: dict, sent_keys: list[str]) -> dict:
    """Record sent keys and the stall episode; drop keys older than KEEP_DAYS."""
    day = view["day"]
    st = {"sent": dict(state.get("sent", {})), "open_stall": state.get("open_stall")}
    for k in sent_keys:
        st["sent"][k] = day
        if k.startswith("stall:"):
            st["open_stall"] = k[len("stall:"):]
        elif k.startswith("recover:"):
            st["open_stall"] = None
    if st["open_stall"] and not view.get("market_open"):
        st["open_stall"] = None                  # the session ended; a new stall next day is a new episode
    cutoff = (datetime.fromisoformat(day) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    st["sent"] = {k: d for k, d in st["sent"].items() if d >= cutoff}
    return st


def rca_excerpt(text: str, max_lines: int = 14, max_chars: int = 1500) -> str:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip() and not ln.startswith("# ")]
    out = "\n".join(lines[:max_lines])
    return out[:max_chars] + ("\n… (full RCA on the dashboard)" if len(lines) > max_lines or len(out) > max_chars else "")


class AlertState:
    def __init__(self, path: Path):
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"sent": {}, "open_stall": None}

    def save(self, state: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        tmp.replace(self.path)


def step(view: dict, store: AlertState, send, cats: set[str] | None = None) -> list[str]:
    """One watcher pass: send new alerts, persist what was delivered. First start primes silently.
    An alert that fails to send is retried on the next pass (it is not marked as sent)."""
    state = store.load()
    new = events(view, state, cats)
    if not store.exists():
        store.save(commit(state, view, [k for k, _, _ in new]))
        send("alerts", "🔔 Telegram alerts are on for the paper account. You will get buys, sells, limits, bot health, "
                       "pre-market picks, the closing summary and the daily RCA. Alerts only: nothing can be controlled from here.")
        return []
    delivered = [k for k, ev, text in new if send(ev, text)]
    if delivered or state.get("open_stall") and not view.get("market_open"):
        store.save(commit(state, view, delivered))
    return delivered
