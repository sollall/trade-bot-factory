"""公開 API の銘柄、約定、板を Binance の取引単位にそろえる。"""
import gzip
import json
from dataclasses import dataclass
from math import isfinite
from urllib.request import Request, urlopen

BN = "https://fapi.binance.com/fapi/v1/"
EDGE = "https://edgex-prod-v2.edgex.exchange/api/v2/public/"
EXT = "https://api.starknet.extended.exchange/api/v1/info/markets"
NADO = "https://gateway.prod.nado.xyz/v1/query?type="
REYA = "https://api.reya.xyz/v2/"
WS = {
    "reya": "wss://ws.reya.xyz/",
    "nado": "wss://gateway.prod.nado.xyz/v1/subscribe",
    "edgex": "wss://edgex-quote-prod-v2.edgex.exchange/api/v1/public/ws",
    "extended": "wss://api.starknet.extended.exchange/stream.extended.exchange/v1/publicTrades",
}
ALIASES = {"XNG": "NATGAS", "WTI": "CL", "XBR": "BZ", "XCU": "COPPER",
           "kPEPE": "1000PEPE", "kBONK": "1000BONK", "ANTHROP": "ANT", "ANTHROPIC": "ANT"}


@dataclass(frozen=True)
class Market:
    venue: str
    key: str
    symbol: str
    units: int = 1


@dataclass(frozen=True)
class Trade:
    market: Market
    ms: int
    price: float
    qty: float
    buy: bool
    uid: str


def get(url):
    req = Request(url, headers={"User-Agent": "market-research/1.0",
                                "Content-Type": "application/json", "Accept-Encoding": "gzip"})
    with urlopen(req, timeout=10) as res:
        raw = res.read()
        return json.loads(gzip.decompress(raw) if res.headers.get("Content-Encoding") == "gzip" else raw)


def binance():
    prices = {r["symbol"]: float(r["price"]) for r in get(BN + "ticker/price")}
    return {r["baseAsset"]: (r["symbol"], prices[r["symbol"]])
            for r in get(BN + "exchangeInfo")["symbols"]
            if r["status"] == "TRADING" and r["quoteAsset"] == "USDT"
            and r["contractType"] in ("PERPETUAL", "TRADIFI_PERPETUAL")
            and prices.get(r["symbol"], 0) > 0}


def listings(venue):
    if venue == "reya":
        for x in get(REYA + "perpMarkets/summary"):
            if x["status"] == "TRADING" and x["symbol"].endswith("RUSDPERP"):
                yield x["symbol"], x["symbol"].removesuffix("RUSDPERP"), x["markPrice"]
    elif venue == "nado":
        status = get(NADO + "symbols")["data"]["symbols"]
        for k, x in get("https://archive.prod.nado.xyz/v2/contracts").items():
            s = status.get(k.removesuffix("_USDT0"), {})
            if k.endswith("-PERP_USDT0") and s.get("trading_status") == "live":
                yield str(x["product_id"]), k.removesuffix("-PERP_USDT0"), x["mark_price"]
    elif venue == "edgex":
        marks = {r["contractId"]: r["markPrice"] for r in get(EDGE + "quote/getTicker")["data"]}
        for x in get(EDGE + "meta/getMetaData")["data"]["contractList"]:
            if (x["enableTrade"] and x["enableOpenPosition"] and x["enableDisplay"]
                    and x["contractName"].endswith("USDC")):
                yield str(x["contractId"]), x["contractName"][:-4], marks.get(x["contractId"])
    elif venue == "extended":
        for x in get(EXT)["data"]:
            if x["type"] == "PERPETUAL" and x["status"] == "ACTIVE" and not x["isRfq"]:
                yield x["name"], x["assetName"], x["marketStats"]["markPrice"]


def markets(venue, refs):
    result, rejected = {}, []
    for key, raw, mark in listings(venue):
        base = raw.removesuffix("_24_5")
        base = ALIASES.get(base, base)
        if base not in refs:
            continue
        symbol, price = refs[base]
        ratio = float(mark or 0) / price
        units = 8 if venue == "nado" and base == "SNDK" and 7.2 <= ratio <= 8.8 else 1
        if not 0.9 <= ratio / units <= 1.1:
            rejected.append(raw)
            continue
        result[key] = Market(venue, key, symbol, units)
    return result, rejected


def subscribe(m):
    if m.venue == "nado":
        return {"method": "subscribe", "stream": {"type": "trade", "product_id": int(m.key)},
                "id": int(m.key)}
    if m.venue == "reya":
        return {"type": "subscribe", "channel": f"/v2/market/{m.key}/perpExecutions"}
    return {"type": "subscribe", "channel": "trades." + m.key}


def prints(venue, msg):
    if venue == "nado" and msg.get("type") == "trade":
        yield (str(msg["product_id"]), int(msg["timestamp"]) // 1_000_000,
               float(msg["price"]) / 1e18, abs(float(msg["taker_qty"])) / 1e18,
               msg["is_taker_buyer"], msg["timestamp"])
    elif venue == "reya" and msg.get("type") == "channel_data":
        for x in msg["data"]:
            if x["type"] == "ORDER_MATCH" and x["side"] in ("B", "A"):
                yield x["symbol"], x["timestamp"], x["price"], x["qty"], x["side"] == "B", x["sequenceNumber"]
    elif venue == "edgex" and msg.get("content", {}).get("dataType") == "changed":
        for x in msg["content"]["data"]:
            yield str(x["contractId"]), x["time"], x["price"], x["size"], not x["isBuyerMaker"], x["ticketId"]
    elif venue == "extended" and msg.get("seq", 0) > 1:
        for x in msg["data"]:
            if x["tT"] == "TRADE" and x["S"] in ("BUY", "SELL"):
                yield x["m"], x["T"], x["p"], x["q"], x["S"] == "BUY", x["i"]


def trades(venue, mapping, msg):
    for key, ms, price, qty, buy, uid in prints(venue, msg):
        m = mapping.get(key)
        if m is None:
            continue
        p, q = float(price) / m.units, float(qty) * m.units
        if isfinite(p) and isfinite(q) and p > 0 and q > 0 and isinstance(buy, bool):
            yield Trade(m, int(ms), p, q, buy, str(uid))


@dataclass(frozen=True, slots=True)
class Quote:
    ms: int
    received: int
    bid: float
    ask: float
    bid_qty: float
    ask_qty: float
