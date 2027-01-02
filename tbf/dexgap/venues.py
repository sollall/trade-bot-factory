"""Reya / Nado / edgeX / Extended / Aster の公開データ (鍵不要)。最良気配・通常約定・銘柄の一覧を、取引所の単位のまま読む。

接続の面倒を見るのは feed.py、ここは取引所ごとの購読文と解釈だけ。
(multigap で 2027-01-01 に確かめたもの。購読の返事の形は 2027-01-02 に確認)

- reya: 銘柄ごとに depth と perpExecutions を購読。depth は返事に上位 100 段の全体、以降は差分 (qty 0 = 消す)。
- nado: 銘柄ごとに best_bid_offer と trade を購読。最良気配は毎回が丸ごと (x18)。**購読しても現在値は送ってこない**ので、
  最良気配が次に動くまでその銘柄の板は無い (REST で埋めると時刻が偽になるので埋めない)。
- edgex: 銘柄ごとに depth.{contractId}.15 と trades.{contractId} を購読。SNAPSHOT のあと差分で、startVersion が直前の endVersion と
  一致しなければ抜けとみなし接続ごと張り直す。{"type":"ping"} には pong を返す。板に時刻が無い。
- extended: 板 (最良 1 段) と約定が別の接続で、どちらも全銘柄が届く。板は seq の抜けで張り直す。動きの無い銘柄は動くまで届かない。
- aster: 1 通でまとめて購読 (1 接続 200 本まで)。板は上位 5 段が毎回丸ごと届く。動きの無い銘柄は動くまで届かない。
"""
import gzip
import json
from dataclasses import dataclass
from math import isfinite
from urllib.request import Request, urlopen

EDGE = "https://edgex-prod-v2.edgex.exchange/api/v2/public/"
EXT = "https://api.starknet.extended.exchange/api/v1/info/markets"
NADO = "https://gateway.prod.nado.xyz/v1/query?type="
NADO_CONTRACTS = "https://archive.prod.nado.xyz/v2/contracts"
REYA = "https://api.reya.xyz/v2/"
WS = {
    "reya": "wss://ws.reya.xyz/",
    "nado": "wss://gateway.prod.nado.xyz/v1/subscribe",
    "edgex": "wss://edgex-quote-prod-v2.edgex.exchange/api/v1/public/ws",
    "extended": "wss://api.starknet.extended.exchange/stream.extended.exchange/v1/publicTrades",
    "aster": "wss://fstream.asterdex.com/ws",
}
ASTER = "https://fapi.asterdex.com/fapi/v1/"
EXT_BOOKS = "wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks?depth=1"
X18 = 10**18


def x18(v) -> float:
    """18 桁の固定小数。整数どうしで割る (float にしてから割ると 47266.00000000001 のようになり、同値の約定を通過と数えてしまう)"""
    return int(v) / X18


class Resync(Exception):
    """連番の抜けなど。接続を張り直してスナップショットから作り直す。"""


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
    """取引所ごとの購読文と解釈。markets は「取引所の中での識別子」の集まり。
    handle は (key, 取引所の時刻 ms, 最良気配 or None) を返す。None は無効化。trades は通常約定だけを返す。ack は購読の返事なら購読の印"""

    name = label = ""
    chunk = 25      # 1 接続で受ける銘柄の数 (板と約定で 2 購読ずつ)
    pace = 0.05     # 購読を送る間隔 (秒)

    def __init__(self, markets):
        self.markets = markets

    url = property(lambda self: WS[self.name])

    def subs(self):
        """[(購読の印, 送る文)]。印の返事が全部来たら、受信できているとみなす"""
        return []

    def ack(self, msg):
        return None

    def trades(self, msg):
        return []

    def reply(self, msg):
        return None

    def handle(self, msg, now):
        return []


class Reya(Venue):
    name, label = "reya", "Reya"
    pace = 0.1      # 受信の上限が 1 接続 20 通/秒

    def __init__(self, markets):
        super().__init__(markets)
        self.books = {}

    def subs(self):
        channels = [f"/v2/market/{k}/{c}" for k in self.markets for c in ("perpExecutions", "depth")]
        return [(c, {"type": "subscribe", "channel": c}) for c in channels]

    def ack(self, msg):
        return msg.get("channel") if msg.get("type") == "subscribed" else None

    def trades(self, msg):
        # 購読の返事 (subscribed) に入っている過去の約定は使わない
        if msg.get("type") == "channel_data" and str(msg.get("channel", "")).endswith("/perpExecutions"):
            for x in msg["data"]:
                if x["type"] == "ORDER_MATCH" and x["side"] in ("B", "A"):
                    yield x["symbol"], x["timestamp"], x["price"], x["qty"], x["side"] == "B", x["sequenceNumber"]

    def handle(self, msg, now):
        t = msg.get("type")
        if t == "subscribed" and str(msg.get("channel", "")).endswith("/depth"):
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
    name, label = "nado", "Nado"

    def subs(self):
        out = []
        for k in self.markets:
            for i, kind in enumerate(("trade", "best_bid_offer")):
                n = int(k) * 2 + i
                out.append((n, {"method": "subscribe", "stream": {"type": kind, "product_id": int(k)}, "id": n}))
        return out

    def ack(self, msg):
        return msg.get("id") if "result" in msg and not msg.get("error") else None

    def trades(self, msg):
        if msg.get("type") == "trade":
            # 約定の番号が無いので、時刻 (ns)・値段・量を番号の代わりにする
            uid = f"{msg['timestamp']}:{msg['price']}:{msg['taker_qty']}"
            yield (str(msg["product_id"]), int(msg["timestamp"]) // 1_000_000, x18(msg["price"]),
                   abs(x18(msg["taker_qty"])), msg["is_taker_buyer"], uid)

    def handle(self, msg, now):
        if msg.get("error"):
            raise Resync(str(msg)[:200])
        if msg.get("type") != "best_bid_offer":
            return []
        key = str(msg.get("product_id"))
        if key not in self.markets:
            return []
        b, bq, a, aq = (_num(x18(msg.get(f) or 0)) for f in ("bid_price", "bid_qty", "ask_price", "ask_qty"))
        ts = int(msg["timestamp"]) // 1_000_000 if msg.get("timestamp") else now
        # 片側が無いとき: 買いは "0"、売りは巨大値 + qty "0" が来る
        top = (b, bq, a, aq) if None not in (b, bq, a, aq) else None
        return [(key, ts, top)]


class EdgeX(Venue):
    name, label = "edgex", "edgeX"

    def __init__(self, markets):
        super().__init__(markets)
        self.books, self.version = {}, {}

    def subs(self):
        channels = [c for k in self.markets for c in (f"trades.{k}", f"depth.{k}.15")]
        return [(c, {"type": "subscribe", "channel": c}) for c in channels]

    def ack(self, msg):
        return msg.get("channel") if msg.get("type") == "subscribed" else None

    def trades(self, msg):
        content = msg.get("content") or {}
        if str(msg.get("channel", "")).startswith("trades.") and content.get("dataType", "").lower() == "changed":
            for x in content["data"]:
                yield str(x["contractId"]), x["time"], x["price"], x["size"], not x["isBuyerMaker"], x["ticketId"]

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
    """板と約定の入口が別。どちらもつなぐだけで全銘柄が届く (購読の文は無い)"""

    name, label = "extended", "Extended"
    url = EXT_BOOKS
    chunk = 10_000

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


class ExtendedTrades(Extended):
    url = WS["extended"]

    def handle(self, msg, now):
        return []

    def trades(self, msg):
        if (msg.get("seq") or 0) > 1:     # 1 通目は過去の約定
            for x in msg["data"]:
                if x["tT"] == "TRADE" and x["S"] in ("BUY", "SELL"):
                    yield x["m"], x["T"], x["p"], x["q"], x["S"] == "BUY", x["i"]


class Aster(Venue):
    name, label = "aster", "Aster"
    chunk = 75

    def subs(self):
        return [(1, {"method": "SUBSCRIBE", "params": [f"{k.lower()}@{c}" for k in self.markets for c in ("depth5@100ms", "aggTrade")], "id": 1})]

    def ack(self, msg):
        return msg.get("id") if "result" in msg and not msg.get("error") else None

    def trades(self, msg):
        if msg.get("e") == "aggTrade":     # m = 買い手が板に置いていた側
            yield msg["s"], msg["T"], msg["p"], msg["q"], not msg["m"], msg["a"]

    def handle(self, msg, now):
        if msg.get("error") or "code" in msg:
            raise Resync(str(msg)[:200])
        if msg.get("e") != "depthUpdate" or msg.get("s") not in self.markets:
            return []
        book = Book()
        book.load(msg["b"], msg["a"])
        return [(msg["s"], int(msg["E"]), book.top())]


VENUES = {v.name: v for v in (Reya, Nado, EdgeX, Extended, Aster)}


# ---- 銘柄の一覧 (REST)


@dataclass(frozen=True)
class Listing:
    key: str              # 取引所の中での識別子
    base: str             # 基軸の名前 (kPEPE・1000PEPE のような倍率つきもある)
    mark: float
    funding_per_hour: float
    tick: float
    size_step: float
    min_qty: float
    min_usd: float = 0.0
    band: float | None = None    # 指値を置ける範囲 (マークからの割合)。None = 制限なしとみなす


def get(url):
    req = Request(url, headers={"User-Agent": "trade-bot-factory", "Accept-Encoding": "gzip"})
    with urlopen(req, timeout=15) as res:
        raw = res.read()
        return json.loads(gzip.decompress(raw) if res.headers.get("Content-Encoding") == "gzip" else raw)


def _rows(venue):
    """取引できる perp の行。資金調達は 1 時間あたりの率にそろえる (買いがプラスの率を払う)"""
    if venue == "reya":
        rules = {x["symbol"]: x for x in get(REYA + "perpMarketDefinitions")}
        for x in get(REYA + "perpMarkets/summary"):
            r = rules.get(x["symbol"])
            if r and x["status"] == "TRADING" and x["symbol"].endswith("RUSDPERP"):
                # fundingRate は 1 時間あたりの % (公式の API 仕様)
                yield (x["symbol"], x["symbol"].removesuffix("RUSDPERP"), x["markPrice"], float(x["fundingRate"]) / 100,
                       r["tickSize"], r["qtyStepSize"], r["minOrderQty"], 0)
    elif venue == "nado":
        rules = get(NADO + "symbols")["data"]["symbols"]
        for name, x in get(NADO_CONTRACTS).items():
            r = rules.get(name.removesuffix("_USDT0"), {})
            if name.endswith("-PERP_USDT0") and r.get("trading_status") == "live":
                # funding_rate は 24 時間あたり (公式文書)。min_size は USD の額
                yield (str(x["product_id"]), name.removesuffix("-PERP_USDT0"), x["mark_price"], float(x["funding_rate"]) / 24,
                       x18(r["price_increment_x18"]), x18(r["size_increment"]), 0, x18(r["min_size"]))
    elif venue == "edgex":
        now = {x["contractId"]: x for x in get(EDGE + "quote/getTicker")["data"]}
        for r in get(EDGE + "meta/getMetaData")["data"]["contractList"]:
            x = now.get(r["contractId"])
            if x and r["enableTrade"] and r["enableOpenPosition"] and r["enableDisplay"] and r["contractName"].endswith("USDC"):
                yield (str(r["contractId"]), r["contractName"][:-4], x["markPrice"],
                       float(x["fundingRate"]) * 60 / float(r["fundingRateIntervalMin"]),
                       r["tickSize"], r["stepSize"], r["minOrderSize"], 0)
    elif venue == "extended":
        for x in get(EXT)["data"]:
            if x["type"] == "PERPETUAL" and x["status"] == "ACTIVE" and not x["isRfq"]:
                s, r = x["marketStats"], x["tradingConfig"]
                yield (x["name"], x["assetName"], s["markPrice"], s["fundingRate"],
                       r["minPriceChange"], r["minOrderSizeChange"], r["minOrderSize"], 0)
    elif venue == "aster":
        now = {x["symbol"]: x for x in get(ASTER + "premiumIndex")}
        hours = {x["symbol"]: x["fundingIntervalHours"] for x in get(ASTER + "fundingInfo")}
        for r in get(ASTER + "exchangeInfo")["symbols"]:
            s = r["symbol"]
            if (r["status"], r["contractType"], s) != ("TRADING", "PERPETUAL", r["baseAsset"] + "USDT") or s not in now or "STOCK" in (r.get("underlyingSubType") or []):
                continue
            f = {x["filterType"]: x for x in r["filters"]}
            band = f["PERCENT_PRICE"]
            yield (s, r["baseAsset"], now[s]["markPrice"], float(now[s]["lastFundingRate"]) / float(hours.get(s) or 8),
                   f["PRICE_FILTER"]["tickSize"], f["LOT_SIZE"]["stepSize"], f["LOT_SIZE"]["minQty"], f["MIN_NOTIONAL"]["notional"],
                   round(min(float(band["multiplierUp"]) - 1, 1 - float(band["multiplierDown"])), 6))
    else:
        raise ValueError(venue)


def listings(venue) -> list[Listing]:
    out = []
    for key, base, *nums in _rows(venue):
        try:
            x = Listing(key, base, *(float(n) for n in nums))
        except (TypeError, ValueError):   # 値段がまだ無い銘柄など
            continue
        if x.mark > 0 and x.tick > 0 and x.size_step > 0:
            out.append(x)
    return out
