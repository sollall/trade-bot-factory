"""Paradex 公開用。pdxgap の SBE schema 1 v3 から通常約定と RPI なしの板だけを読む。"""
import asyncio
import json
import logging
import struct
import time

from .feeds import Market, Trade, get

API = "https://api.prod.paradex.trade/v1/"
URL = "wss://ws.api.prod.paradex.trade/v1?sbeSchemaId=1&sbeSchemaVersion=3"


def discover(refs):
    products = get(API + "markets?asset_kind=PERP")["results"]
    marks = {x["symbol"]: float(x["mark_price"] or 0)
             for x in get(API + "markets/summary?market=ALL")["results"]
             if x["symbol"].endswith("-USD-PERP")}
    markets, rejected = {}, []
    for product in products:
        key, raw = product["symbol"], product["base_currency"]
        if key == "BB-USD-PERP" or product["trading_mode"] != "STANDARD":
            continue
        base = "1000" + raw[1:] if raw.startswith("k") else raw
        if base not in refs:
            continue
        symbol, price = refs[base]
        if not 0.9 < marks.get(key, 0) / price < 1.1:
            rejected.append(raw)
            continue
        markets[key] = Market("paradex", key, symbol)
    return markets, rejected


def string(data, i):
    n = data[i]
    if i + 1 + n > len(data):
        raise ValueError("truncated string")
    return data[i + 1:i + n + 1].decode(), i + n + 1


class Decoder:
    def __init__(self, mapping, book, reset, trade):
        self.mapping, self.book, self.reset, self.trade = mapping, book, reset, trade
        self.levels = {}

    def receive(self, raw):
        length, kind, schema, version = struct.unpack_from("<HHHH", raw)
        offset = 8 + length
        if schema != 1 or offset > len(raw):
            raise ValueError("SBE header")
        if kind == 1:
            _, seq, _, side, px, size, ts, typ = struct.unpack_from("<qqqBqqqB", raw, 8)
            key, offset = string(raw, offset)
            if typ == 1 and side in (1, 2) and key in self.mapping:
                uid = string(raw, offset)[0] if version >= 2 and offset < len(raw) else None
                self.trade(Trade(self.mapping[key], ts // 1000, px / 1e8, size / 1e8,
                                 side == 1, uid or str(seq)), time.time_ns() // 1_000_000)
            return
        if kind != 3:
            return
        ts, seq, delta = struct.unpack_from("<qqB", raw, 8)
        changes = []
        for _ in range(2):
            width, n = struct.unpack_from("<HH", raw, offset)
            offset += 4
            if width < 16 and n:
                raise ValueError("SBE depth")
            changes.append([struct.unpack_from("<qq", raw, offset + i * width) for i in range(n)])
            offset += n * width
        key, _ = string(raw, offset)
        market = self.mapping[key]
        prev, sides = self.levels.get(key, (None, ({}, {})))
        if not delta:
            sides = ({}, {})
        elif prev is None or seq != prev + 1:
            raise ValueError(f"{key} 板の連番欠損")
        for levels, rows in zip(sides, changes):
            for px, size in rows:
                if size:
                    levels[px] = size
                else:
                    levels.pop(px, None)
        self.levels[key] = (seq, sides)
        bids, asks = sides
        if not bids or not asks:
            self.reset(market)
            return
        b, a = max(bids), min(asks)
        self.book(market, ts // 1000, b / 1e8, bids[b] / 1e8, a / 1e8, asks[a] / 1e8)


async def run(mapping, makers, book, reset, trade):
    import websockets

    channels = [f"trades.{m.key}" for m in mapping.values() if m.symbol in makers]
    channels += [f"order_book.{k}.deltas" for k in mapping]
    if len(channels) > 200:
        raise ValueError("Paradex 1接続の購読数を超えています")
    retry = 2
    while True:
        decoder = Decoder(mapping, book, reset, trade)
        try:
            async with websockets.connect(URL, max_size=2**24, close_timeout=1) as ws:
                async def send():
                    for i, ch in enumerate(channels, 1):
                        await ws.send(json.dumps(dict(jsonrpc="2.0", method="subscribe",
                                                      id=i, params={"channel": ch})))
                        await asyncio.sleep(.15)

                sender = asyncio.create_task(send())
                pending = set(range(1, len(channels) + 1))
                deadline = time.monotonic() + 10 + len(channels) * .2
                try:
                    while True:
                        if sender.done():
                            sender.result()
                        if pending and time.monotonic() > deadline:
                            raise TimeoutError(f"{len(pending)} 購読未確認")
                        raw = await asyncio.wait_for(ws.recv(), 30)
                        if isinstance(raw, bytes):
                            decoder.receive(raw)
                        else:
                            msg = json.loads(raw)
                            if msg.get("error"):
                                raise ValueError(str(msg)[:140])
                            if msg.get("id") in pending and msg.get("result") is not None:
                                pending.remove(msg["id"])
                                if not pending:
                                    retry = 2
                                    logging.info("paradex 購読確認 %d", len(channels))
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
        except (websockets.WebSocketException, OSError, struct.error, ValueError, IndexError) as exc:
            logging.getLogger(__name__).warning("paradex 再接続 %s", exc)
        finally:
            for market in mapping.values():
                reset(market)
        await asyncio.sleep(retry)
        retry = min(60, retry * 2)
