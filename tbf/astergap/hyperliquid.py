"""Hyperliquid public perpetual feeds mapped to the paper engine's market events."""

import json
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from urllib.request import Request, urlopen

from tbf.astergap.markets import Rules, contracts, rows
from tbf.astergap.paper import AsterEngine
from tbf.pdxgap.book import floor_to
from tbf.pdxgap.market import BUY, MarketInfo
from tbf.pdxgap.strategy import EXIT

URL = "wss://api.hyperliquid.xyz/ws"
CHANNELS = ("l2Book", "activeAssetCtx", "trades")
HOUR = 3_600_000


def rules_for(symbols, universe, bn_rows):
    bn = contracts(bn_rows)
    native = {x["name"] + "USDT": x for x in universe if not x.get("isDelisted")}
    rules = {}
    for m in symbols:
        if m not in native or m not in bn:
            continue
        dp = int(native[m]["szDecimals"])
        limits = {f["filterType"]: f for f in bn[m]["filters"]}
        hedge = limits["MARKET_LOT_SIZE"]
        if not 0 <= dp <= 6 or float(hedge["stepSize"]) <= 0:
            raise ValueError(f"invalid increments: {m}")
        info = MarketInfo(m, m, 1.0, 10.0 ** (dp - 6), 10.0 ** (-dp), 10.0, float(hedge["stepSize"]))
        # No exchange-specific order capacity or oracle price bands assumed here.
        rules[m] = Rules(
            info,
            info.size_step,
            float("inf"),
            0.0,
            float("inf"),
            float(hedge["minQty"]),
            float(hedge["maxQty"]),
            float(limits["MIN_NOTIONAL"]["notional"]),
        )
    if not rules:
        raise ValueError("no matching Hyperliquid perpetuals")
    return rules


def discover(symbols):
    req = Request(
        "https://api.hyperliquid.xyz/info", b'{"type":"meta"}', {"Content-Type": "application/json"}
    )
    with urlopen(req, timeout=15) as resp:
        universe = json.load(resp)["universe"]
    return rules_for(symbols, universe, rows("https://fapi.binance.com/fapi/v1/exchangeInfo"))


def price_limit(price, tick, side):
    """Five significant digits with a decimal cap. All integer prices are permitted."""
    p = Decimal(str(price))
    decimals = min(-Decimal(str(tick)).normalize().as_tuple().exponent, max(0, 4 - p.adjusted()))
    unit = Decimal(1).scaleb(-decimals)
    return float(p.quantize(unit, rounding=ROUND_FLOOR if side == BUY else ROUND_CEILING))


class HyperliquidEngine(AsterEngine):
    maker_venue = "hyperliquid"

    def _set(self, info, role, side, price, qty, post_only, at):
        price = price_limit(price, info.tick, side)
        if role != EXIT:
            qty = floor_to(self.cfg.order_usd / price, info.size_step) if price > 0 else 0.0
        if price <= 0 or qty <= 0:
            self._cancel(info.pdx, role, at)
            return
        super()._set(info, role, side, price, qty, post_only, at)


class PublicFeed:
    """One normalizer per connection. Trade IDs are hashes, not ordered counters."""

    def __init__(self, markets, started):
        self.coins = {m.removesuffix("USDT"): m for m in markets}
        self.started = started
        self.seen = {}
        self.prune_at = started
        self.pending = {(coin, ch) for coin in self.coins for ch in CHANNELS}

    async def subscribe(self, ws):
        for coin in self.coins:
            for ch in CHANNELS:
                subscription = {"type": ch, "coin": coin}
                if ch == "l2Book":
                    # Default snapshots can be farther apart than the 5s freshness cutoff.
                    subscription["fast"] = True
                await ws.send(json.dumps({"method": "subscribe", "subscription": subscription}))

    def events(self, msg, received):
        ch = msg["channel"]
        d = msg.get("data")
        if ch == "subscriptionResponse":
            sub = d["subscription"]
            self.pending.discard((sub["coin"], sub["type"]))
            return
        if ch == "error":
            raise ValueError(f"Hyperliquid subscription: {d}")
        if ch == "l2Book":
            bids, asks = [[(lv["px"], lv["sz"]) for lv in side] for side in d["levels"]]
            yield dict(s=self.coins[d["coin"]], e="depthUpdate", E=d["time"], u=d["time"], b=bids, a=asks)
        elif ch == "activeAssetCtx":
            ctx = d["ctx"]
            yield dict(
                s=self.coins[d["coin"]],
                e="markPriceUpdate",
                E=received,
                p=ctx["markPx"],
                funding_px=ctx["oraclePx"],
                r=ctx["funding"],
                T=(received // HOUR + 1) * HOUR,
            )
        elif ch == "trades":
            if received >= self.prune_at:
                self.seen = {key: ts for key, ts in self.seen.items() if ts >= received - 3000}
                self.prune_at = received + 1000
            for row in sorted(d, key=lambda x: x["time"]):
                ts = row["time"]
                key = (row["coin"], ts, row["tid"])
                if ts < self.started or key in self.seen:
                    continue
                if row["side"] not in ("A", "B"):
                    raise ValueError("unknown trade side")
                self.seen[key] = ts
                yield dict(
                    s=self.coins[row["coin"]],
                    e="aggTrade",
                    E=ts,
                    T=ts,
                    p=row["px"],
                    q=row["sz"],
                    m=row["side"] == "A",
                    a=row["tid"],
                )
