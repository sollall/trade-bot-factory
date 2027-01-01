"""Reya / Nado / edgeX / Extended の最良売買気配 (BBO + 数量) を公開 websocket だけで取り続ける。

使い方::

    await run_books(groups, on_book, on_reset)

- groups: {venue: {market.key: Market}}。4 社の任意の部分集合でよい。
- on_book(market, timestamp_ms, bid, bid_qty, ask, ask_qty): 最良気配が変わったときだけ呼ぶ。
  価格は ÷units、数量は ×units 済み。timestamp_ms は取引所の時刻 (edgeX は載っていないので受信時刻)。
- on_reset(market): 切断・片側が空・板が交差・連番の抜けのときに即呼ぶ。次の on_book までその板は無効。

取引所ごとの取り方 (公開ドキュメントと 2027-01-01 の実データで確認):
- reya: ``/v2/market/{symbol}/depth`` を銘柄ごとに購読。subscribed の contents に上位 100 段の
  スナップショット、以降は差分 (qty 0 = 消す)。受信の上限は 1 接続 20 通/秒 (burst 1200) なので
  購読は 0.1 秒おき。
- nado: ``best_bid_offer`` を銘柄ごとに購読。毎回が最良気配の丸ごと (x18)。**購読しても現在値は
  送ってこない**ので、最良気配が次に動くまでその銘柄は届かない (REST で埋めると時刻が偽になるので埋めない)。
- edgex: ``depth.{contractId}.15`` を銘柄ごとに購読。SNAPSHOT のあと CHANGED 差分 (size 0 = 消す)、
  startVersion が直前の endVersion と一致しなければ抜けとみなし接続ごと張り直す。
  サーバの {"type":"ping"} には pong を返す。メッセージに時刻が無いので受信時刻を使う。
- extended: ``/orderbooks?depth=1`` の 1 本で全銘柄の最良 1 段が毎回丸ごと届く。seq の抜けは張り直し。
  動きの無い銘柄は、動くまで届かない。

1 本あたりの購読数は CHUNK で区切り、接続ごとに独立して再接続する (指数バックオフ、最大 60 秒)。
同じ板を受信時刻だけ新しくして送り直すことはしない (板が変わったときだけ on_book)。
"""
import asyncio
import json
import logging
import time
from math import isfinite

from .feeds import WS

EXT_BOOKS = "wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks?depth=1"
CHUNK = {"reya": 50, "nado": 50, "edgex": 50, "extended": 10_000}
PACE = {"reya": 0.1, "nado": 0.05, "edgex": 0.05, "extended": 0.0}
IDLE = 60.0  # これだけ何も来なければ接続が死んだとみなす
X18 = 1e18


class Resync(Exception):
    """連番の抜けなど。接続を張り直してスナップショットから作り直す。"""


def _now():
    return int(time.time() * 1000)


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if isfinite(v) and v > 0 else None


class Book:
    """価格 → 数量。差分を当てて最良を返す。"""

    def __init__(self):
        self.bids, self.asks = {}, {}

    def load(self, bids, asks):
        self.bids, self.asks = {}, {}
        self.apply(bids, asks)

    def apply(self, bids, asks):
        for side, rows in ((self.bids, bids), (self.asks, asks)):
            for px, qty in rows:
                p = _num(px)
                if p is None:
                    continue
                q = _num(qty)
                if q is None:
                    side.pop(p, None)
                else:
                    side[p] = q

    def top(self):
        if not self.bids or not self.asks:
            return None
        b, a = max(self.bids), min(self.asks)
        return b, self.bids[b], a, self.asks[a]


class Venue:
    """取引所ごとの購読文と解釈。handle は (key, ts_ms, top or None) を返す。top=None は無効化。"""

    name = ""

    def __init__(self, markets):
        self.markets = markets

    url = property(lambda self: WS[self.name])

    def subs(self):
        return []

    def reply(self, msg):
        return None

    def handle(self, msg, now):
        return []


class Reya(Venue):
    name = "reya"

    def __init__(self, markets):
        super().__init__(markets)
        self.books = {}

    def subs(self):
        return [{"type": "subscribe", "channel": f"/v2/market/{k}/depth"} for k in self.markets]

    def handle(self, msg, now):
        t = msg.get("type")
        if t == "subscribed":
            d = msg.get("contents") or {}
        elif t == "channel_data" and str(msg.get("channel", "")).endswith("/depth"):
            d = msg.get("data") or {}
        elif t == "error":
            raise Resync(str(msg)[:200])
        else:
            return []
        key = d.get("symbol") or str(msg.get("channel", "")).split("/")[-2]
        if key not in self.markets:
            return []
        rows = lambda side: [(x.get("px"), x.get("qty")) for x in d.get(side) or []]
        book = self.books.get(key)
        if d.get("type") == "SNAPSHOT":
            book = self.books[key] = Book()
            book.load(rows("bids"), rows("asks"))
        elif d.get("type") == "UPDATE" and book is not None:
            book.apply(rows("bids"), rows("asks"))
        else:
            return []
        ts = d.get("updatedAt") or msg.get("timestamp") or now
        return [(key, int(ts), book.top())]


class Nado(Venue):
    name = "nado"

    def subs(self):
        return [{"method": "subscribe", "stream": {"type": "best_bid_offer", "product_id": int(k)},
                 "id": int(k)} for k in self.markets]

    def handle(self, msg, now):
        if msg.get("error"):
            raise Resync(str(msg)[:200])
        if msg.get("type") != "best_bid_offer":
            return []
        key = str(msg.get("product_id"))
        if key not in self.markets:
            return []
        b, bq, a, aq = (_num(msg.get(f)) for f in ("bid_price", "bid_qty", "ask_price", "ask_qty"))
        ts = int(msg["timestamp"]) // 1_000_000 if msg.get("timestamp") else now
        # 片側が無いとき: 買いは "0"、売りは巨大値 + qty "0" が来る
        top = (b / X18, bq / X18, a / X18, aq / X18) if None not in (b, bq, a, aq) else None
        return [(key, ts, top)]


class EdgeX(Venue):
    name = "edgex"

    def __init__(self, markets):
        super().__init__(markets)
        self.books, self.version = {}, {}

    def subs(self):
        return [{"type": "subscribe", "channel": f"depth.{k}.15"} for k in self.markets]

    def reply(self, msg):
        if msg.get("type") == "ping":
            return {"type": "pong", "time": msg.get("time")}
        return None

    def handle(self, msg, now):
        if msg.get("type") == "error":
            raise Resync(str(msg)[:200])
        if msg.get("type") != "quote-event" or not str(msg.get("channel", "")).startswith("depth."):
            return []
        out = []
        for d in (msg.get("content") or {}).get("data") or []:
            key = str(d.get("contractId"))
            if key not in self.markets:
                continue
            rows = lambda side: [(x.get("price"), x.get("size")) for x in d.get(side) or []]
            kind = d.get("depthType")
            if kind == "SNAPSHOT":
                book = self.books[key] = Book()
                book.load(rows("bids"), rows("asks"))
            elif kind == "CHANGED" and key in self.books:
                if str(d.get("startVersion")) != self.version.get(key):
                    raise Resync(f"edgex {key} version gap")
                book = self.books[key]
                book.apply(rows("bids"), rows("asks"))
            else:
                continue
            self.version[key] = str(d.get("endVersion"))
            out.append((key, now, book.top()))
        return out


class Extended(Venue):
    name = "extended"
    url = EXT_BOOKS

    def __init__(self, markets):
        super().__init__(markets)
        self.seq = None

    def handle(self, msg, now):
        seq = msg.get("seq")
        if isinstance(seq, int):
            if self.seq is not None and seq != self.seq + 1:
                raise Resync(f"extended seq {self.seq} -> {seq}")
            self.seq = seq
        d = msg.get("data") or {}
        key = d.get("m")
        if key not in self.markets or msg.get("type") != "SNAPSHOT":
            return []  # depth=1 は毎回 SNAPSHOT。DELTA が来たら解釈せず無視する
        b = (d.get("b") or [{}])[0]
        a = (d.get("a") or [{}])[0]
        vals = [_num(b.get("p")), _num(b.get("q")), _num(a.get("p")), _num(a.get("q"))]
        return [(key, int(msg.get("ts") or now), tuple(vals) if None not in vals else None)]


VENUES = {v.name: v for v in (Reya, Nado, EdgeX, Extended)}


async def _connection(cls, markets, on_book, on_reset, connect):
    """1 本の接続を持ち続ける。切れたら抱えている銘柄を全部無効にして張り直す。"""
    try:
        from websockets.exceptions import ConnectionClosed, WebSocketException
    except ModuleNotFoundError:
        # dev グループのテストは通信を差し替え、WebSocket 依存なしでも動かす。
        ConnectionClosed = WebSocketException = ()

    backoff = 1.0
    while True:
        venue = cls(markets)
        last = {}  # key -> 直近に送った (bid, bq, ask, aq)。None は無効化済み
        started = time.monotonic()
        wait = None
        try:
            async with connect(venue.url) as ws:
                # edgeX は受信時刻を使う。購読送信中も並行して板を読み、滞留を防ぐ。
                async def subscribe():
                    for sub in venue.subs():
                        await ws.send(json.dumps(sub))
                        if PACE[cls.name]:
                            await asyncio.sleep(PACE[cls.name])

                sender = asyncio.create_task(subscribe())
                try:
                    await asyncio.sleep(0)  # 最初の購読を送ってから受信を始める
                    while True:
                        if sender.done():
                            sender.result()
                        raw = await asyncio.wait_for(ws.recv(), IDLE)
                        msg = json.loads(raw)
                        if not isinstance(msg, dict):
                            continue
                        pong = venue.reply(msg)
                        if pong is not None:
                            await ws.send(json.dumps(pong))
                        for key, ts, top in venue.handle(msg, _now()):
                            m = markets[key]
                            if top is not None:
                                b, bq, a, aq = top
                                top = (b / m.units, bq * m.units, a / m.units, aq * m.units)
                                if not (top[0] < top[2]):  # 交差・同値は壊れた板として扱う
                                    top = None
                            if top == last.get(key, "none"):
                                continue
                            last[key] = top
                            if top is None:
                                on_reset(m)
                            else:
                                on_book(m, ts, *top)
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
        except ConnectionClosed as exc:
            logging.getLogger(__name__).warning("%s 板を再接続 %s", cls.name, exc)
            rcvd = exc.rcvd
            if rcvd is not None and rcvd.code == 4029 and "retry_after_ms=" in (rcvd.reason or ""):
                try:
                    wait = int(rcvd.reason.split("retry_after_ms=")[1].split()[0]) / 1000 + 1
                except ValueError:
                    pass
        except (OSError, ValueError, KeyError, IndexError, TypeError, Resync) as exc:
            logging.getLogger(__name__).warning("%s 板を再接続 %s", cls.name, exc)
        except WebSocketException as exc:
            logging.getLogger(__name__).warning("%s 板を再接続 %s", cls.name, exc)
        for key, top in last.items():
            if top is not None:
                on_reset(markets[key])
        if time.monotonic() - started > 60:
            backoff = 1.0
        await asyncio.sleep(max(wait or 0, backoff))
        backoff = min(backoff * 2, 60.0)


def _default_connect(url):
    import websockets

    return websockets.connect(url, open_timeout=10, close_timeout=1, max_size=2 ** 24,
                              ping_interval=20, ping_timeout=20)


async def run_books(groups, on_book, on_reset, connect=_default_connect):
    """groups の全銘柄の最良気配を流し続ける。戻らない (キャンセルで止める)。"""
    tasks = []
    for venue, markets in groups.items():
        cls = VENUES[venue]
        keys = list(markets)
        size = CHUNK[venue]
        for i in range(0, len(keys), size):
            part = {k: markets[k] for k in keys[i:i + size]}
            tasks.append(_connection(cls, part, on_book, on_reset, connect))
    if tasks:
        await asyncio.gather(*tasks)
