"""Read only public CBRS prices, depth, and settled funding."""
import json
import math
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

LT = "https://mainnet.zklighter.elliot.ai/api/v1/"
HL = "https://api.hyperliquid.xyz/info"
COIN = "xyz:CBRS"
HOUR = 3600
WINDOW = 168


def read(url, body=None):
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "trade-bot-factory"})
    with urllib.request.urlopen(req, timeout=8) as response:
        return json.load(response)


def number(value, *, signed=False):
    x = float(value)
    if not math.isfinite(x) or (not signed and x <= 0):
        raise ValueError("invalid market data")
    return x


def rates(lighter, hyper):
    a, b = {}, {}
    for row in lighter["fundings"]:
        ts = int(row["timestamp"])
        if ts % HOUR or ts in a:
            raise ValueError("invalid Lighter hour")
        sign = {"long": 1, "short": -1}[row["direction"]]
        rate, value = (number(row[k], signed=True) for k in ("rate", "value"))
        if not 0 <= rate <= 100 or value < 0:
            raise ValueError("invalid Lighter funding")
        a[ts] = sign * rate / 100, sign * value
    for row in hyper:
        ts, offset = divmod(int(row["time"]), HOUR * 1000)
        ts *= HOUR
        if row["coin"] != COIN or offset > 60000 or ts in b:
            raise ValueError("invalid Hyperliquid hour")
        b[ts] = number(row["fundingRate"], signed=True)
    return {t: (*a[t], b[t]) for t in a.keys() & b.keys()}


def history(now):
    start = now - 174 * HOUR
    lt = read(LT + f"fundings?market_id=175&resolution=1h&start_timestamp={start}&end_timestamp={now}&count_back=174")
    hl = read(HL, dict(type="fundingHistory", coin=COIN, startTime=start * 1000, endTime=now * 1000))
    return rates(lt, hl)


def depth(rows, price, size, descending):
    levels = [(number(r[price]), number(r[size])) for r in rows]
    return sorted(levels, reverse=descending)


def vwap(levels, qty):
    remaining = qty
    cost = 0.0
    for price, size in levels:
        take = min(size, remaining)
        cost += take * price
        remaining -= take
        if remaining <= 1e-10:
            return cost / qty
    return None


@dataclass(frozen=True)
class Snapshot:
    ts: int
    oracle: float
    lt_bid: list
    lt_ask: list
    hl_bid: list
    hl_ask: list

    def prices(self, qty):
        prices = tuple(vwap(side, qty) for side in (self.lt_bid, self.lt_ask, self.hl_bid, self.hl_ask))
        return None if None in prices else prices


def parse(ts, details, meta, lt, hl):
    d = details["order_book_details"][0]
    if (d["market_id"] != 175 or d["symbol"] != "CBRS" or d["market_type"] != "perp"
            or d["status"] != "active" or number(d["multiplier"]) != 1
            or d["supported_size_decimals"] < 2 or number(d["min_base_amount"]) > .03
            or number(d["min_quote_amount"]) > 10):
        raise ValueError("Lighter contract changed")
    (u, ctx), = [(u, ctx) for u, ctx in zip(meta[0]["universe"], meta[1], strict=True) if u["name"] == COIN]
    if u.get("isDelisted") or u["szDecimals"] != 2 or hl["coin"] != COIN:
        raise ValueError("Hyperliquid contract changed")
    if abs(ts - int(hl["time"]) / 1000) > 5:
        raise ValueError("stale HL depth")
    bids, asks = hl["levels"]
    s = Snapshot(ts, number(ctx["oraclePx"]),
                 depth(lt["bids"], "price", "remaining_base_amount", True),
                 depth(lt["asks"], "price", "remaining_base_amount", False),
                 depth(bids, "px", "sz", True), depth(asks, "px", "sz", False))
    for bid, ask in ((s.lt_bid, s.lt_ask), (s.hl_bid, s.hl_ask)):
        if not bid or not ask or bid[0][0] >= ask[0][0]:
            raise ValueError("empty or crossed book")
    return s


def snapshot():
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(read, LT + "orderBookDetails?market_id=175"),
                pool.submit(read, HL, dict(type="metaAndAssetCtxs", dex="xyz")),
                pool.submit(read, LT + "orderBookOrders?market_id=175&limit=100"),
                pool.submit(read, HL, dict(type="l2Book", coin=COIN))]
        inputs = [job.result() for job in jobs]
    if time.monotonic() - start > 5:
        raise ValueError("depth request window exceeded")
    return parse(int(time.time()), *inputs)
