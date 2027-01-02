"""取引所の WebSocket 1 本を持ち続ける。つなぎ直し・止める決まりは gap-paradex と同じ (tbf/pdxgap/feeds.py)"""

from __future__ import annotations

import asyncio
import json
import time
from math import isfinite

from websockets.asyncio.client import connect

from tbf.pdxgap.feeds import FeedFatal, FeedStatus, _call, _log, _Retry, _until, now_ms

ACK_TIMEOUT_SEC = 30


class VenueConn:
    """names は {取引所の中での識別子: bot での銘柄名}。books・trades は、この接続で何を受けるか (Extended だけ別々の接続)"""

    def __init__(self, name: str, cls, names: dict[str, str], eng, books: bool = True, trades: bool = True) -> None:
        self.cls, self.names, self.eng, self.books, self.trades = cls, names, eng, books, trades
        self.status = FeedStatus(name)

    def handle(self, venue, msg: dict, now: int) -> None:
        """取引所の文 1 つ。形が崩れていれば例外 (つなぎ直す)。エンジンの側の例外は FeedFatal (プロセスを止める)"""
        for key, _, top in venue.handle(msg, now):
            if key in self.names:
                _call(self.eng.on_top, self.names[key], now, top)
        for key, ms, price, qty, buy, uid in venue.trades(msg):
            p, q = float(price), float(qty)
            if key in self.names and isinstance(buy, bool) and isfinite(p) and isfinite(q) and p > 0 and q > 0:
                _call(self.eng.on_venue_trade, self.names[key], now, int(ms), buy, p, q, str(uid))

    async def run(self, stop: asyncio.Event) -> None:
        retry, markets = _Retry(self.status), sorted(self.names.values())
        while not stop.is_set():
            venue = self.cls(self.names)
            try:
                async with connect(venue.url, max_size=2**24, open_timeout=20, close_timeout=1) as ws:
                    subs = venue.subs()
                    pending = {tag for tag, _ in subs}

                    def up() -> None:
                        self.status.connected = True
                        retry.ok()
                        _log(f"{self.status.name}: 受信できている ({len(markets)} 銘柄)")
                        if self.trades:
                            _call(self.eng.on_trades_up, markets, now_ms())

                    async def send() -> None:
                        for _, text in subs:
                            await ws.send(json.dumps(text))
                            await asyncio.sleep(venue.pace)

                    async def read() -> None:
                        sender = asyncio.create_task(send())   # 購読を送りながら読む (たまると時刻がずれる)
                        deadline = time.monotonic() + ACK_TIMEOUT_SEC + len(subs) * venue.pace
                        try:
                            async for raw in ws:
                                t = now_ms()
                                self.status.last_msg = t / 1000
                                self.status.messages += 1
                                if sender.done():
                                    sender.result()
                                msg = json.loads(raw)
                                if not isinstance(msg, dict):
                                    continue
                                pong = venue.reply(msg)
                                if pong is not None:
                                    await ws.send(json.dumps(pong))
                                pending.discard(venue.ack(msg))
                                if not pending and not self.status.connected:
                                    up()
                                elif pending and time.monotonic() > deadline:
                                    raise RuntimeError(f"購読の返事が来ない: {sorted(map(str, pending))[:5]}")
                                self.handle(venue, msg, t)
                        finally:
                            sender.cancel()
                            await asyncio.gather(sender, return_exceptions=True)

                    await _until(asyncio.create_task(read()), stop, self.status)
            except FeedFatal:
                raise
            except Exception as e:  # noqa: BLE001
                if not stop.is_set():
                    _log(f"{self.status.name}: 切れた: {type(e).__name__}: {e}")
            self.status.connected = False
            t = now_ms()
            if self.books and not stop.is_set():
                for m in markets:
                    _call(self.eng.on_top, m, t, None)
            if self.trades:
                _call(self.eng.on_trades_down, markets, t)
            if stop.is_set():
                break
            await retry.failed(stop)
