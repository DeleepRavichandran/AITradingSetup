"""SmartStream WebSocket feed: packets decoded at the offsets Angel One's SDK uses, ticks built into end-stamped 1-minute
candles, a real WebSocket round trip (headers, subscribe, binary packets, reconnect) against a local server, polling
fallback when the stream is unhealthy, and raw tick evidence linked to every built candle. All test data is constructed;
the real Angel One stream is only exercised on the laptop."""
import json
import struct
import threading
import time

import pandas as pd
import pytest

from nseql.screening.store import ScreeningStore
from nseql.screening.stream import HybridMinuteFeed, MinuteBuilder, SmartStream, parse_packet

IST = "Asia/Kolkata"


def ms(hhmmss: str, day="2026-12-04") -> int:
    return int(pd.Timestamp(f"{day} {hhmmss}", tz=IST).tz_convert("UTC").value // 1_000_000)


def packet(token: str, ts_ms: int, ltp: float, day_vol: int, seq: int = 1, mode: int = 2) -> bytes:
    """Built independently from the SDK's documented layout (little-endian)."""
    b = bytearray(123)
    b[0], b[1] = mode, 1
    t = token.encode()
    b[2:2 + len(t)] = t                                  # NUL-terminated in a 25-byte field
    struct.pack_into("<qqq", b, 27, seq, ts_ms, round(ltp * 100))
    struct.pack_into("<qqq", b, 51, 10, round(ltp * 100), day_vol)
    struct.pack_into("<dd", b, 75, 1000.0, 1200.0)
    struct.pack_into("<qqqq", b, 91, 50000, 51000, 49000, 49900)
    return bytes(b)


def test_packet_decoding_matches_the_sdk_layout():
    p = parse_packet(packet("1594", ms("10:00:05"), 1645.35, 1_234_567, seq=42))
    assert p == {"mode": 2, "exchange": 1, "token": "1594", "seq": 42, "exchange_ts_ms": ms("10:00:05"), "ltp": 1645.35,
                 "last_qty": 10, "avg_price": 1645.35, "day_volume": 1_234_567}
    assert parse_packet(b"\x00" * 20) is None


def test_ticks_become_end_stamped_minute_candles_with_volume_from_the_cumulative_count():
    b = MinuteBuilder({"1594": "INFY"})
    for t, px, v in (("10:00:05", 100.0, 1000), ("10:00:30", 101.5, 1300), ("10:00:59", 99.0, 1500),
                     ("10:01:10", 100.2, 1800), ("10:01:40", 100.4, 2100)):
        b.tick(parse_packet(packet("1594", ms(t), px, v)), time.time())
    first = b.flush(pd.Timestamp("2026-12-04 10:01:30"))
    assert first == [{"symbol": "INFY", "ts": pd.Timestamp("2026-12-04 10:01:00"), "open": 100.0, "high": 101.5, "low": 99.0,
                      "close": 99.0, "volume": 500.0}]                    # first candle counts from the first tick seen
    b.tick(parse_packet(packet("1594", ms("10:00:58"), 50.0, 2200)), time.time())   # a tick for a closed minute: ignored
    second = b.flush(pd.Timestamp("2026-12-04 10:02:02"))                 # clock passes 10:02 + grace
    assert len(second) == 1 and second[0]["ts"] == pd.Timestamp("2026-12-04 10:02:00") and second[0]["volume"] == 600.0
    assert second[0]["low"] == 100.2 and second[0]["close"] == 100.4
    raw = b.drain_raw()
    assert len(raw) == 2 and raw[0]["endpoint"] == "smartstream" and len(raw[0]["rows"]) == 3 and raw[0]["candle"][1:] == [100.0, 101.5, 99.0, 99.0, 500.0]
    assert b.flush(pd.Timestamp("2026-12-04 10:05")) == []


def test_built_candles_keep_their_ticks_as_linked_evidence(tmp_path):
    b = MinuteBuilder({"1594": "INFY"})
    b.tick(parse_packet(packet("1594", ms("10:00:05"), 100.0, 1000)), 1.0)
    b.flush(pd.Timestamp("2026-12-04 10:01:03"))
    st = ScreeningStore(tmp_path / "s.sqlite")
    st.add_raw(b.drain_raw())
    link = st.raw_for("INFY", "2026-12-04T10:01:00")
    assert len(link) == 1 and link[0]["endpoint"] == "smartstream" and link[0]["close"] == 100.0 and link[0]["provider_ts"].startswith("ticks ")
    assert st.db.execute("SELECT payload FROM raw_payloads").fetchone()[0].startswith("[[")


class Session:
    jwt, api_key, client_code, feed_token = "JWT123", "KEY", "C123", "FEED9"

    def ensure_login(self):
        self.jwt = "JWT-new"


@pytest.fixture
def server():
    from websockets.sync.server import serve
    seen = {"headers": [], "subs": [], "conns": 0}

    def handler(ws):
        seen["conns"] += 1
        seen["headers"].append({k.lower(): v for k, v in ws.request.headers.raw_items()})
        seen["subs"].append(json.loads(ws.recv(timeout=5)))
        n = seen["conns"]
        for t, px, v in (("10:00:05", 100.0 * n, 1000), ("10:00:40", 101.0 * n, 1400), ("10:01:02", 102.0 * n, 1700)):
            ws.send(packet("1594", ms(t), px, v))
        time.sleep(0.3)
        if n == 1:
            return                                          # the server drops the first connection: client must reconnect
        time.sleep(5)

    srv = serve(handler, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv, seen
    srv.shutdown()


class Poller:
    tokens = [{"symbol": "INFY", "token": "1594"}]

    def __init__(self):
        self.calls, self.last, self.errors, self.last_cycle = 0, {}, {}, {}

    def fetch(self, now, need=None):
        self.calls += 1
        return [{"symbol": "INFY", "ts": pd.Timestamp(now).floor("min"), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]

    def drain_raw(self):
        return []

    def health(self, now, market_open):
        return {"symbols": 1, "stale_symbols": []}


def test_real_websocket_round_trip_subscribe_reconnect_and_fallback(server):
    srv, seen = server
    port = srv.socket.getsockname()[1]
    clock = {"t": time.time()}
    stream = SmartStream([{"symbol": "INFY", "token": "1594"}], Session(), url=f"ws://127.0.0.1:{port}", clock=lambda: clock["t"])
    stream._stop.wait = lambda s: time.sleep(0.2)          # fast reconnect for the test
    poller = Poller()
    feed = HybridMinuteFeed(stream, poller, clock=lambda: clock["t"])
    for _ in range(100):
        if seen["conns"] >= 2 and stream.ticks >= 6:
            break
        time.sleep(0.1)
        clock["t"] = time.time()
    h = seen["headers"][0]
    assert h["authorization"] == "JWT123" and h["x-api-key"] == "KEY" and h["x-client-code"] == "C123" and h["x-feed-token"] == "FEED9"
    assert seen["subs"][0]["action"] == 1 and seen["subs"][0]["params"] == {"mode": 2, "tokenList": [{"exchangeType": 1, "tokens": ["1594"]}]}
    assert stream.reconnects >= 1 and stream.ticks >= 6 and stream.healthy()
    bars = feed.fetch(pd.Timestamp("2026-12-04 10:02:05"))
    assert poller.calls == 0 and bars and all(b["symbol"] == "INFY" for b in bars)   # healthy: no polling at all
    assert poller.last["INFY"] == max(b["ts"] for b in bars)                     # the fallback would resume after these
    clock["t"] += 120                                                            # no tick for 2 minutes
    assert not stream.healthy()
    fb = feed.fetch(pd.Timestamp("2026-12-04 10:05:05"))
    assert poller.calls == 1 and fb and "polling fallback" in feed.status and feed.health(None, True)["stream"]["fallback_cycles"] == 1
    stream.stop()


def test_refused_handshake_is_recorded_and_the_poller_covers():
    calls = {"n": 0}

    def refuse(url, headers):
        calls["n"] += 1
        raise ConnectionError("server rejected WebSocket connection: HTTP 401")
    stream = SmartStream([{"symbol": "INFY", "token": "1594"}], Session(), connect=refuse)
    stream._stop.wait = lambda s: time.sleep(0.05)
    poller = Poller()
    feed = HybridMinuteFeed(stream, poller)
    for _ in range(40):
        if calls["n"] >= 3:
            break
        time.sleep(0.05)
    assert "401" in stream.error and not stream.healthy()
    assert feed.fetch(pd.Timestamp("2026-12-04 10:05:05")) and poller.calls == 1
    stream.stop()
