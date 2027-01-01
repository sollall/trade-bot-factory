"""指値対象の公開約定と Binance bookTicker の配信。"""
import asyncio
import json
import logging
import time

from . import feeds
from .feeds import Quote


def ms():
    return time.time_ns() // 1_000_000


async def subscribe(ws, mapping):
    for m in mapping.values():
        await ws.send(json.dumps(feeds.subscribe(m)))
        await asyncio.sleep(0.18)


def consume(bot, venue, mapping, msg, now):
    if venue == "binance":
        x = msg["data"]
        bot.quote(x["s"], Quote(int(x["T"]), now, float(x["b"]), float(x["a"]),
                                float(x["B"]), float(x["A"])))
    else:
        for trade in feeds.trades(venue, mapping, msg):
            bot.trade(trade, now)


async def stream(bot, venue, url, mapping, symbols=(), on_reset=None):
    import websockets

    backoff = 2
    while True:
        started = ms()
        try:
            async with websockets.connect(url, open_timeout=10, close_timeout=1,
                                          max_size=2**24) as ws:
                logging.info("%s 接続 %d 銘柄", venue, len(mapping) or len(symbols))
                sender = None
                if venue not in ("binance", "extended"):
                    sender = asyncio.create_task(subscribe(ws, mapping))
                try:
                    async for raw in ws:
                        if sender and sender.done():
                            sender.result()
                        msg = json.loads(raw)
                        if venue == "edgex" and msg.get("type") == "ping":
                            await ws.send(json.dumps({"type": "pong", "time": msg["time"]}))
                            continue
                        if msg.get("error") or msg.get("type") == "error":
                            raise ValueError(str(msg)[:240])
                        consume(bot, venue, mapping, msg, ms())
                finally:
                    if sender:
                        sender.cancel()
                        await asyncio.gather(sender, return_exceptions=True)
        except (websockets.WebSocketException, OSError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            logging.getLogger(__name__).warning("%s 配信中断 %s", venue, exc)
        finally:
            if on_reset:
                on_reset()
        if ms() - started > 60_000:
            backoff = 2
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)
