import asyncio
import json

import pytest

from tbf.multigap import bbo
from tbf.multigap.feeds import Market


class FakeWS:
    def __init__(self, msgs):
        self.msgs = list(msgs)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(json.loads(s))

    async def recv(self):
        if not self.msgs:
            raise OSError("closed")
        return json.dumps(self.msgs.pop(0))


def run(venue, markets, msgs, monkeypatch):
    """1 回だけ接続して msgs を流し、切断後の on_reset まで見て止める。"""
    books, resets, sockets = [], [], []
    monkeypatch.setattr(bbo, "PACE", dict.fromkeys(bbo.PACE, 0))

    def connect(url):
        ws = FakeWS(msgs)
        sockets.append((url, ws))
        return ws

    async def main():
        task = asyncio.ensure_future(bbo.run_books(
            {venue: markets}, lambda m, *a: books.append((m.key, *a)), lambda m: resets.append(m.key),
            connect=connect))
        for _ in range(50):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    return books, resets, sockets


def test_reya_snapshot_then_update_and_units(monkeypatch):
    m = {"BTCRUSDPERP": Market("reya", "BTCRUSDPERP", "BTCUSDT", 2)}
    msgs = [
        {"type": "subscribed", "channel": "/v2/market/BTCRUSDPERP/depth",
         "contents": {"symbol": "BTCRUSDPERP", "type": "SNAPSHOT", "updatedAt": 1000,
                      "bids": [{"px": "100", "qty": "1"}, {"px": "99", "qty": "2"}],
                      "asks": [{"px": "101", "qty": "3"}]}},
        {"type": "channel_data", "timestamp": 2001, "channel": "/v2/market/BTCRUSDPERP/depth",
         "data": {"symbol": "BTCRUSDPERP", "type": "UPDATE", "updatedAt": 2000,
                  "bids": [{"px": "100", "qty": "0"}], "asks": []}},
        # 深い段だけの変化 → 最良は同じなので送らない
        {"type": "channel_data", "channel": "/v2/market/BTCRUSDPERP/depth",
         "data": {"symbol": "BTCRUSDPERP", "type": "UPDATE", "updatedAt": 3000,
                  "bids": [{"px": "50", "qty": "9"}], "asks": []}},
        # 売りが全部消える → 無効化
        {"type": "channel_data", "channel": "/v2/market/BTCRUSDPERP/depth",
         "data": {"symbol": "BTCRUSDPERP", "type": "UPDATE", "updatedAt": 4000,
                  "bids": [], "asks": [{"px": "101", "qty": "0"}]}},
    ]
    books, resets, sockets = run("reya", m, msgs, monkeypatch)
    assert books == [("BTCRUSDPERP", 1000, 50.0, 2.0, 50.5, 6.0),
                     ("BTCRUSDPERP", 2000, 49.5, 4.0, 50.5, 6.0)]
    assert resets[0] == "BTCRUSDPERP"
    assert sockets[0][1].sent == [{"type": "subscribe", "channel": "/v2/market/BTCRUSDPERP/depth"}]


def test_nado_bbo_x18_and_empty_side(monkeypatch):
    m = {"2": Market("nado", "2", "BTCUSDT")}
    e = 10 ** 18
    msgs = [
        {"result": None, "id": 2},
        {"type": "best_bid_offer", "timestamp": "1798802448874233095", "product_id": 2,
         "bid_price": str(100 * e), "bid_qty": str(e), "ask_price": str(101 * e), "ask_qty": str(2 * e)},
        {"type": "best_bid_offer", "timestamp": "1798802448999000000", "product_id": 2,
         "bid_price": "0", "bid_qty": "0", "ask_price": str(101 * e), "ask_qty": str(2 * e)},
    ]
    books, resets, sockets = run("nado", m, msgs, monkeypatch)
    assert books == [("2", 1798802448874, 100.0, 1.0, 101.0, 2.0)]
    assert resets[0] == "2"
    assert sockets[0][1].sent[0]["stream"] == {"type": "best_bid_offer", "product_id": 2}


def test_edgex_version_gap_resets_and_reconnects(monkeypatch):
    m = {"30000001": Market("edgex", "30000001", "BTCUSDT")}
    snap = {"type": "quote-event", "channel": "depth.30000001.15", "content": {"data": [
        {"contractId": "30000001", "depthType": "SNAPSHOT", "startVersion": "1", "endVersion": "5",
         "bids": [{"price": "100", "size": "1"}], "asks": [{"price": "101", "size": "1"}]}]}}
    ok = {"type": "quote-event", "channel": "depth.30000001.15", "content": {"data": [
        {"contractId": "30000001", "depthType": "CHANGED", "startVersion": "5", "endVersion": "6",
         "bids": [{"price": "100.5", "size": "2"}], "asks": []}]}}
    gap = {"type": "quote-event", "channel": "depth.30000001.15", "content": {"data": [
        {"contractId": "30000001", "depthType": "CHANGED", "startVersion": "9", "endVersion": "10",
         "bids": [{"price": "100.7", "size": "2"}], "asks": []}]}}
    msgs = [{"type": "ping", "time": "1"}, snap, ok, gap]
    books, resets, sockets = run("edgex", m, msgs, monkeypatch)
    assert [b[2:] for b in books] == [(100.0, 1.0, 101.0, 1.0), (100.5, 2.0, 101.0, 1.0)]
    assert resets == ["30000001"]  # 抜けで張り直し → 無効化。100.7 は使わない
    assert {"type": "pong", "time": "1"} in sockets[0][1].sent


def test_extended_all_markets_filter_and_seq_gap(monkeypatch):
    m = {"BTC-USD": Market("extended", "BTC-USD", "BTCUSDT")}
    msgs = [
        {"type": "SNAPSHOT", "ts": 10, "seq": 1,
         "data": {"m": "ETH-USD", "b": [{"p": "1", "q": "1"}], "a": [{"p": "2", "q": "1"}]}},
        {"type": "SNAPSHOT", "ts": 11, "seq": 2,
         "data": {"m": "BTC-USD", "b": [{"p": "100", "q": "0.5"}], "a": [{"p": "101", "q": "0.1"}]}},
        {"type": "SNAPSHOT", "ts": 12, "seq": 4,
         "data": {"m": "BTC-USD", "b": [{"p": "100", "q": "0.6"}], "a": [{"p": "101", "q": "0.1"}]}},
    ]
    books, resets, sockets = run("extended", m, msgs, monkeypatch)
    assert books == [("BTC-USD", 11, 100.0, 0.5, 101.0, 0.1)]
    assert resets == ["BTC-USD"]
    assert sockets[0][0] == bbo.EXT_BOOKS


def test_crossed_book_is_invalid(monkeypatch):
    m = {"BTC-USD": Market("extended", "BTC-USD", "BTCUSDT")}
    msgs = [{"type": "SNAPSHOT", "ts": 1, "seq": 1,
             "data": {"m": "BTC-USD", "b": [{"p": "101", "q": "1"}], "a": [{"p": "100", "q": "1"}]}}]
    books, resets, _ = run("extended", m, msgs, monkeypatch)
    assert books == [] and resets == ["BTC-USD"]


def test_chunks_are_independent_connections(monkeypatch):
    monkeypatch.setattr(bbo, "CHUNK", {**bbo.CHUNK, "nado": 2})
    m = {str(i): Market("nado", str(i), f"S{i}USDT") for i in range(5)}
    _, _, sockets = run("nado", m, [], monkeypatch)
    assert len(sockets) == 3
    assert sorted(len(ws.sent) for _, ws in sockets) == [1, 2, 2]
