import sys
from types import SimpleNamespace

import pytest

from tbf.dydxpaper import feeds


def message(seq, channel, contents, initial=False):
    return dict(message_id=seq, type="subscribed" if initial else "channel_data",
                channel=channel, id="BTC-USD", contents=contents)


def test_snapshot_then_prices_and_trades():
    decode = feeds._Dydx()
    assert decode({"type": "connected", "message_id": 0}) == []
    trade = dict(id="abc", price="50000", size="0.1", side="SELL",
                 type="LIQUIDATED", createdAt="2026-12-30T04:13:04.550Z")
    assert decode(message(1, "v4_trades", {"trades": [trade]}, True)) == []
    initial = {"markets": {"BTC-USD": {"oraclePrice": "50010"}}}
    assert decode(message(2, "v4_markets", initial, True)) == [
        dict(type="oracle", price=50010, initial=True)
    ]
    assert decode(message(3, "v4_markets", {"oraclePrices": {"ETH-USD": {}}})) == []
    oracle = {"oraclePrices": {"BTC-USD": {"oraclePrice": "50001", "effectiveAt": trade["createdAt"]}}}
    assert decode(message(4, "v4_markets", oracle)) == [
        dict(type="oracle", price=50001, initial=False, source_ms=1798603984550)
    ]
    trades = [trade, dict(trade, id="xyz", type="LIMIT", side="BUY")]
    assert decode(message(5, "v4_trades", {"trades": trades})) == [
        dict(type="trade", price=50000, size=.1, id="abc", side="SELL",
             kind="LIQUIDATED", source_ms=1798603984550),
        dict(type="trade", price=50000, size=.1, id="xyz", side="BUY",
             kind="LIMIT", source_ms=1798603984550),
    ]


def test_book_absolute_updates_delete_top_and_reject_gap():
    decode = feeds._Dydx()
    snapshot = dict(bids=[dict(price="100", size="1"), dict(price="99", size="2")],
                    asks=[dict(price="101", size=".1")])
    assert decode(message(0, "v4_orderbook", snapshot, True)) == [
        dict(type="book", bid=100, ask=101, bid_size=1, ask_size=.1)
    ]
    diff = dict(bids=[["100", "0"]], asks=[["101", ".25"]])
    assert decode(message(1, "v4_orderbook", diff)) == [
        dict(type="book", bid=99, ask=101, bid_size=2, ask_size=.25)
    ]
    with pytest.raises(ValueError, match="gap"):
        decode(message(3, "v4_orderbook", diff))


def test_reference_must_be_finite_and_not_crossed():
    msg = dict(e="bookTicker", s="BTCUSDT", T=1234, b="100", B="1.2", a="101", A="2.3")
    assert feeds._binance(msg) == [
        dict(type="ref", bid=100, ask=101, bid_size=1.2, ask_size=2.3, source_ms=1234)
    ]
    for k, v in (("b", "101"), ("B", "-1"), ("a", "nan"), ("A", "inf")):
        with pytest.raises(ValueError):
            feeds._binance(dict(msg, **{k: v}))


def test_transient_lock_blocks_quotes_then_recovers_and_persistent_cross_resets(monkeypatch):
    decode = feeds._Dydx()
    snapshot = dict(bids=[dict(price="100", size="1")], asks=[dict(price="101", size=".1")])
    decode(message(0, "v4_orderbook", snapshot, True))
    assert decode(message(1, "v4_orderbook", {"bids": [["101", "1"]]})) == [{"type": "book_unavailable"}]
    assert decode(message(2, "v4_orderbook", {"bids": [["101", "0"]]}))[0]["bid"] == 100
    assert decode(message(3, "v4_orderbook", {"asks": [["99", "1"]]})) == [{"type": "book_unavailable"}]
    assert decode(message(4, "v4_orderbook", {"asks": [["99", "2"]]})) == []
    monkeypatch.setattr(feeds.time, "monotonic", lambda: decode.invalid_since + 2)  # ちょうど 1 秒だと小数の丸めで 1 未満になることがある
    with pytest.raises(ValueError, match="book unavailable"):
        decode(message(5, "v4_orderbook", {"asks": [["99", "3"]]}))


async def test_disconnect_resets_before_reconnect_and_propagates_consumer_failure(monkeypatch):
    received, waits = [], []

    async def events(venue, url):
        yield {"type": "book"}
        raise TimeoutError()

    def emit(e):
        received.append(e)
        if len(received) >= 3:
            raise OSError("consumer")

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setitem(sys.modules, "websockets", SimpleNamespace(WebSocketException=ConnectionError))
    monkeypatch.setattr(feeds, "_events", events)
    monkeypatch.setattr(feeds.asyncio, "sleep", sleep)
    with pytest.raises(OSError, match="consumer"):
        await feeds._listen("dydx", "", emit)
    assert [e["type"] for e in received] == ["book", "reset", "book"]
    assert received[1]["venue"] == "dydx"
    assert waits == [1]
