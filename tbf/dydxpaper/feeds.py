"""BTC の公開 WebSocket を受信順にペーパー用イベントに変換する。"""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime

DYDX = "wss://indexer.dydx.trade/v4/ws"
BINANCE = "wss://fstream.binance.com/public/ws/btcusdt@bookTicker"
MARKET = "BTC-USD"


def _ms(iso: str) -> int:
    t = datetime.fromisoformat(iso)
    if t.tzinfo is None:
        raise ValueError("timestamp without timezone")
    return round(t.timestamp() * 1000)


def _positive(raw) -> float:
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid price or size")
    return value


def _quote(kind, bid, ask, bid_size, ask_size, **extra) -> dict:
    if bid >= ask:
        raise ValueError("crossed book")
    return dict(type=kind, bid=bid, ask=ask, bid_size=bid_size, ask_size=ask_size, **extra)


def _binance(msg: dict) -> list[dict]:
    if msg["s"] != "BTCUSDT" or msg["e"] != "bookTicker":
        raise ValueError("unexpected reference feed")
    return [_quote("ref", _positive(msg["b"]), _positive(msg["a"]),
                   _positive(msg["B"]), _positive(msg["A"]), source_ms=int(msg["T"]))]


def _trade(trade: dict) -> dict:
    if not trade["id"] or trade["side"] not in ("BUY", "SELL"):
        raise ValueError("invalid trade")
    return dict(type="trade", id=trade["id"], side=trade["side"], price=_positive(trade["price"]),
                size=_positive(trade["size"]), kind=trade["type"], source_ms=_ms(trade["createdAt"]))


class _Dydx:
    """接続をまたいで板を使わない。message_id は全チャネルで連番。"""

    def __init__(self):
        self.sequence = -1
        self.bids = {}
        self.asks = {}
        self.invalid_since = None

    def __call__(self, msg: dict) -> list[dict]:
        if msg["message_id"] != self.sequence + 1:
            raise ValueError("dYdX sequence gap")
        self.sequence += 1
        if msg["type"] == "connected":
            return []
        if msg["type"] not in ("subscribed", "channel_data"):
            raise ValueError("unexpected dYdX response")
        initial = msg["type"] == "subscribed"
        channel, data = msg["channel"], msg["contents"]
        if channel == "v4_markets":
            if initial:
                price = data["markets"][MARKET]["oraclePrice"]
                return [dict(type="oracle", price=_positive(price), initial=True)]
            oracle = data.get("oraclePrices", {}).get(MARKET)
            if not oracle:
                return []
            return [dict(type="oracle", price=_positive(oracle["oraclePrice"]),
                         source_ms=_ms(oracle["effectiveAt"]), initial=False)]
        if msg["id"] != MARKET:
            raise ValueError("unexpected instrument")
        if channel == "v4_trades":
            # 購読開始時の履歴は注文の約定に使わない。
            return [] if initial else [_trade(t) for t in data["trades"]]
        if channel != "v4_orderbook":
            raise ValueError("unexpected channel")
        for side, book in (("bids", self.bids), ("asks", self.asks)):
            if initial:
                book.clear()
            for level in data.get(side, ()):
                p, q = (level["price"], level["size"]) if initial else level
                p = _positive(p)
                if float(q) == 0:
                    book.pop(p, None)
                else:
                    book[p] = _positive(q)
        bid, ask = max(self.bids, default=0), min(self.asks, default=0)
        # 片側ずつ届く途中で一時的に板が交差する。直るまで古い気配も使わせない。
        if not bid or bid >= ask:
            if self.invalid_since is None:
                self.invalid_since = time.monotonic()
                return [{"type": "book_unavailable"}]
            if time.monotonic() - self.invalid_since >= 1:
                raise ValueError("dYdX book unavailable")
            return []
        self.invalid_since = None
        return [_quote("book", bid, ask, self.bids[bid], self.asks[ask])]


async def _events(venue, url):
    import websockets

    async with websockets.connect(url, open_timeout=8, close_timeout=1) as ws:
        decode = _Dydx() if venue == "dydx" else _binance
        # 同時に購読すると初回スナップショットが連番通りに届かないことがある。
        channels = iter(("v4_trades", "v4_markets", "v4_orderbook"))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            msg = json.loads(raw)
            for event in decode(msg):
                yield event
            if venue == "dydx" and msg["type"] in ("connected", "subscribed"):
                channel = next(channels, None)
                if channel:
                    request = dict(type="subscribe", channel=channel, batched=False)
                    if channel != "v4_markets":
                        request["id"] = MARKET
                    await ws.send(json.dumps(request))


async def _listen(venue, url, emit):
    import websockets

    delay = 1
    while True:
        start = asyncio.get_running_loop().time()
        events = _events(venue, url)
        while True:
            try:
                event = await anext(events)
            except (OSError, websockets.WebSocketException, ValueError, KeyError, TypeError) as exc:
                emit(dict(type="reset", venue=venue, reason=type(exc).__name__ + ": " + str(exc)[:100]))
                break
            emit(event)
        if asyncio.get_running_loop().time() - start >= 30:
            delay = 1
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)


async def stream(emit) -> None:
    """通信が途切れたらその取引所だけ再購読する。emit の例外は呼び出し元に返す。"""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_listen("dydx", DYDX, emit))
        tasks.create_task(_listen("binance", BINANCE, emit))
