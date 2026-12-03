"""Live 1-minute candles from Angel One's SmartStream WebSocket (push), with the candle-polling feed as an automatic fallback.

Why: on 2026-12-03 Angel One refused 1,408 of 2,801 getCandleData requests ("exceeding access rate") although the lab
stayed far below the published limit (other users report the same), leaving 34- and 81-minute gaps. The WebSocket is
Angel One's supported live-data route and is not subject to that request limit.

Protocol (taken from Angel One's own Python SDK, smartapi-python 1.5.5, SmartApi/smartWebSocketV2.py):
  URL        wss://smartapisocket.angelone.in/smart-stream
  headers    Authorization (session JWT), x-api-key, x-client-code, x-feed-token
  subscribe  {"correlationID", "action": 1, "params": {"mode": 2 (QUOTE), "tokenList": [{"exchangeType": 1, "tokens": [...]}]}}
  heartbeat  WebSocket ping every 10 s
  packet     little-endian: [0] mode u8, [1] exchange u8, [2:27] token (NUL-terminated), [27:35] sequence i64,
             [35:43] exchange timestamp i64 (epoch ms), [43:51] last traded price i64 (paise),
             QUOTE adds [51:59] last traded qty, [59:67] average price, [67:75] volume traded for the day i64, ...
Candles are BUILT by the lab from these ticks (open/high/low/close of the traded prices inside each exchange minute,
volume = change of the day's cumulative volume) and labelled as such; each built candle keeps its raw ticks as evidence
and the post-close reconciliation compares the day with Angel One's own daily candle.
"""
from __future__ import annotations

import json
import struct
import threading
import time
import uuid
from collections import defaultdict

import pandas as pd

URL = "wss://smartapisocket.angelone.in/smart-stream"
QUOTE, NSE_CM = 2, 1
STALE_S = 30.0               # no tick for this long during the session: the stream is not trusted, the poller takes over
GRACE_S = 2.0                # a minute's candle is emitted this long after the minute ends (late ticks still counted)


def parse_packet(b: bytes) -> dict | None:
    """Decode one binary market-data packet (offsets as in Angel One's SDK). Prices are converted from paise."""
    if len(b) < 51:
        return None
    mode, exch = b[0], b[1]
    token = b[2:27].split(b"\x00", 1)[0].decode("ascii", "replace")
    seq, ts_ms, ltp = struct.unpack_from("<qqq", b, 27)
    out = {"mode": mode, "exchange": exch, "token": token, "seq": seq, "exchange_ts_ms": ts_ms, "ltp": ltp / 100.0}
    if mode in (2, 3) and len(b) >= 123:
        ltq, avg, vol = struct.unpack_from("<qqq", b, 51)
        out.update({"last_qty": ltq, "avg_price": avg / 100.0, "day_volume": vol})
    return out


def _minute_end(ts_ms: int) -> pd.Timestamp:
    """End-stamped IST minute (the platform's candle convention) containing an exchange timestamp."""
    t = pd.Timestamp(ts_ms, unit="ms", tz="UTC").tz_convert("Asia/Kolkata").tz_localize(None)
    return t.floor("min") + pd.Timedelta(minutes=1)


class MinuteBuilder:
    """Turns ticks into end-stamped 1-minute candles per symbol. A candle is final once a tick of a later minute arrives
    or the clock passes its end by GRACE_S. Volume is the change in the day's cumulative volume; for a symbol's first
    candle of the session the volume before its first tick is unknown, so it counts from that first tick."""

    def __init__(self, token_to_symbol: dict[str, str]):
        self.sym = token_to_symbol
        self.cur: dict[str, dict] = {}
        self.base_vol: dict[str, float] = {}           # cumulative day volume at the end of the previous candle
        self.done: list[dict] = []
        self.raw: list[dict] = []
        self.lock = threading.Lock()

    def tick(self, p: dict, received: float) -> None:
        s = self.sym.get(p["token"])
        if s is None or p["ltp"] <= 0:
            return
        end = _minute_end(p["exchange_ts_ms"])
        with self.lock:
            c = self.cur.get(s)
            if c is not None and end > c["ts"]:
                self._close(s)
                c = None
            if c is not None and end < c["ts"]:
                return                                   # a tick for a minute already closed: ignored (counted)
            vol = p.get("day_volume")
            if c is None:
                if s not in self.base_vol and vol is not None:
                    self.base_vol[s] = float(vol)        # session's first tick: volume before it is unknown
                c = self.cur[s] = {"ts": end, "open": p["ltp"], "high": p["ltp"], "low": p["ltp"], "close": p["ltp"], "vol": vol, "ticks": []}
            c["high"], c["low"], c["close"] = max(c["high"], p["ltp"]), min(c["low"], p["ltp"]), p["ltp"]
            if vol is not None:
                c["vol"] = vol
            c["ticks"].append([p["exchange_ts_ms"], p["ltp"], vol, p["seq"], round(received, 3)])

    def _close(self, s: str) -> None:
        c = self.cur.pop(s)
        base = self.base_vol.get(s)
        volume = max(0.0, float(c["vol"]) - base) if (c["vol"] is not None and base is not None) else 0.0
        if c["vol"] is not None:
            self.base_vol[s] = float(c["vol"])
        bar = {"symbol": s, "ts": c["ts"], "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"], "volume": volume}
        self.done.append(bar)
        self.raw.append({"fetched_at": time.time(), "provider": "angelone", "endpoint": "smartstream", "symbol": s, "token": None,
                         "req_from": (c["ts"] - pd.Timedelta(minutes=1)).isoformat(), "req_to": c["ts"].isoformat(), "rows": c["ticks"],
                         "status": "ok", "error": None,
                         "candle": [c["ts"].isoformat(), bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]]})

    def flush(self, now) -> list[dict]:
        """Close every candle whose minute ended at least GRACE_S ago; return all finished candles since the last call."""
        now = pd.Timestamp(now)
        with self.lock:
            for s in [s for s, c in self.cur.items() if c["ts"] + pd.Timedelta(seconds=GRACE_S) <= now]:
                self._close(s)
            out, self.done = self.done, []
        return out

    def drain_raw(self) -> list[dict]:
        with self.lock:
            out, self.raw = self.raw, []
        return out


class SmartStream:
    """Background WebSocket client: connects, subscribes, decodes, reconnects with backoff. Never raises into the caller."""

    def __init__(self, tokens: list[dict], session, *, url: str = URL, connect=None, clock=time.time):
        self.tokens, self.session, self.url, self.clock = tokens, session, url, clock
        self.builder = MinuteBuilder({str(t["token"]): t["symbol"] for t in tokens})
        self._connect = connect
        self.connected, self.last_tick, self.ticks, self.reconnects, self.bad_packets = False, 0.0, 0, 0, 0
        self.error: str | None = None
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, name="angel-smartstream", daemon=True)
            self.thread.start()

    def stop(self) -> None:
        self._stop.set()

    def healthy(self) -> bool:
        return self.connected and (self.clock() - self.last_tick) < STALE_S

    def _headers(self, bearer: bool) -> dict:
        s = self.session
        if not s.jwt:
            s.ensure_login()
        jwt = s.jwt if not bearer or s.jwt.startswith("Bearer ") else f"Bearer {s.jwt}"
        return {"Authorization": jwt, "x-api-key": s.api_key, "x-client-code": s.client_code, "x-feed-token": s.feed_token or ""}

    def _run(self) -> None:
        backoff, bearer, auth_fail = 2.0, False, 0
        while not self._stop.is_set():
            try:
                if self._connect is not None:
                    ws = self._connect(self.url, self._headers(bearer))
                else:
                    from websockets.sync.client import connect
                    ws = connect(self.url, additional_headers=self._headers(bearer), ping_interval=10, ping_timeout=20,
                                 open_timeout=15, max_size=2**20)
                with ws:
                    ws.send(json.dumps({"correlationID": uuid.uuid4().hex[:10], "action": 1,
                                        "params": {"mode": QUOTE, "tokenList": [{"exchangeType": NSE_CM,
                                                                                 "tokens": [str(t["token"]) for t in self.tokens]}]}}))
                    self.connected, self.error, backoff = True, None, 2.0
                    while not self._stop.is_set():
                        try:
                            msg = ws.recv(timeout=5)
                        except TimeoutError:
                            continue
                        if isinstance(msg, str):
                            continue                                     # "pong" / control text
                        p = parse_packet(msg)
                        if p is None:
                            self.bad_packets += 1
                            continue
                        self.ticks += 1
                        self.last_tick = self.clock()
                        self.builder.tick(p, self.last_tick)
            except Exception as e:  # noqa: BLE001 - recorded; the poller covers while the stream is down
                self.error = f"{type(e).__name__}: {str(e)[:200]}"
                if "401" in self.error or "403" in self.error:             # handshake refused: the SDK sends the raw JWT;
                    auth_fail += 1                                         # try the other header form, and every second
                    bearer = not bearer                                    # refusal log in again for a fresh session
                    if auth_fail % 2 == 0:
                        self.session.jwt = None
            self.connected = False
            if self._stop.is_set():
                break
            self.reconnects += 1
            self._stop.wait(backoff)
            backoff = min(60.0, backoff * 2)


class HybridMinuteFeed:
    """The live feed the scheduler uses: candles built from the WebSocket; the existing candle poller takes over whenever
    the stream is not healthy, and fills in a symbol whose candle is missing on the retry pass."""
    kind = "live_poll"

    def __init__(self, stream: SmartStream, poller, clock=time.time):
        self.stream, self.poller, self.clock = stream, poller, clock
        self.tokens = poller.tokens
        self.label = "Angel One SmartStream (1-minute candles built from exchange ticks; candle polling as fallback)"
        self.status, self.errors, self.last_cycle = "starting", {}, {}
        self.used_fallback = 0
        stream.start()

    def fetch(self, now, need=None) -> list[dict]:
        now = pd.Timestamp(now)
        bars = self.stream.builder.flush(now)
        if not self.stream.healthy():
            self.used_fallback += 1
            polled = self.poller.fetch(now, need=need)
            self.status = f"stream not healthy ({self.stream.error or 'no ticks'}): polling fallback, {len(polled)} candles"
            self.errors, self.last_cycle = self.poller.errors, {**self.poller.last_cycle, "source": "polling fallback"}
            return bars + polled
        for b in bars:                                   # the fallback poller resumes after what the stream delivered
            if b["ts"] > self.poller.last.get(b["symbol"], pd.Timestamp.min):
                self.poller.last[b["symbol"]] = b["ts"]
        self.errors = {}
        self.last_cycle = {"source": "stream", "candles": len(bars), "ticks_total": self.stream.ticks,
                           "reconnects": self.stream.reconnects}
        self.status = f"ok: stream, {len(bars)} candles"
        return bars

    def drain_raw(self) -> list[dict]:
        return self.stream.builder.drain_raw() + self.poller.drain_raw()

    def health(self, now, market_open: bool) -> dict:
        h = self.poller.health(now, market_open) if not self.stream.healthy() else {"symbols": len(self.tokens), "stale_symbols": []}
        return {**h, "stream": {"connected": self.stream.connected, "healthy": self.stream.healthy(),
                                "seconds_since_tick": round(self.clock() - self.stream.last_tick, 1) if self.stream.last_tick else None,
                                "ticks": self.stream.ticks, "reconnects": self.stream.reconnects, "bad_packets": self.stream.bad_packets,
                                "error": self.stream.error, "fallback_cycles": self.used_fallback}}
