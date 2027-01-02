"""
Hyperliquid をヘッジ先と基準の値段に使うための公開データ (鍵不要)。gap-paradex が使う。

- 対象は標準の perp。dexgap では設定 hl_dexes で、別の運営者の市場 (HIP-3) の xyz も足せる。銘柄の名前は "xyz:GOLD" の形で、
  手数料は銘柄ごとに違う (taker_fee)
- REST POST /info {"type":"metaAndAssetCtxs"}: 数量の刻み・マーク・資金調達の率 (60 秒ごと)
- WebSocket l2Book (fast): 片側 5 段の板。板が動かなくても約 0.5 秒ごとに届く (2027-01-02 に 8 銘柄・40 秒で確認。
  fast を付けないと 18 秒ほど空くことがあり、古い板の判定に引っかかる)
- 基準の値段は約定値ではなく、板の仲値。約定がまばらな銘柄では、最後の約定が 10 秒より古くなって指値を置けないため
MarketInfo・MarketData の bn_* の欄は「ヘッジ先」の欄としてそのまま使う (銘柄の名前は Hyperliquid の coin)。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable

from websockets.asyncio.client import connect

from tbf.http import request_retrying
from tbf.pdxgap.feeds import FeedFatal, FeedStatus, Pacer, _call, _log, _Retry, _until, now_ms
from tbf.pdxgap.market import MarketInfo, pdx_core, pdx_market_info, pdx_perps

REST = "https://api.hyperliquid.xyz/info"
WS = "wss://api.hyperliquid.xyz/ws"
HOUR_MS = 3_600_000
MAX_LAG_MS = 5000       # 取引所の時刻からこれより遅れて届いた板は使わない
SUBSCRIBE_TIMEOUT_SEC = 30


async def meta_and_ctxs(http, pacer: Pacer, dex: str = "") -> tuple[list[dict], list[dict]]:
    body = json.dumps({"type": "metaAndAssetCtxs", **({"dex": dex} if dex else {})})
    status, text = await pacer.run(lambda: request_retrying(http, "POST", REST, {"content-type": "application/json"}, body))
    if status != 200:
        raise RuntimeError(f"Hyperliquid metaAndAssetCtxs: HTTP {status} {text[:200]}")
    meta, ctxs = json.loads(text)
    return meta["universe"], ctxs


def listed(universe: list[dict]) -> dict[str, dict]:
    return {x["name"]: x for x in universe if not x.get("isDelisted")}


def taker_fee(row: dict, base: float) -> float:
    """HIP-3 の銘柄の taker。公式の手数料の頁の式 (2027-01-02 に確認)。割引 (紹介・ステーキング・担保) は入れない"""
    scale = float(row.get("deployerFeeScale") or 0)
    return base * (scale + 1 if scale < 1 else scale * 2) * (0.1 if row.get("growthMode") == "enabled" else 1.0)


def match(core: str, mult: int, hl: dict[str, dict]) -> tuple[str, float, float] | None:
    """元の名前と 1 枚あたりの倍率から (Hyperliquid の coin, ratio, 数量の刻み)。無ければ None"""
    hit, hl_mult = (hl[core], 1) if core in hl else (hl.get("k" + core), 1000)
    return None if hit is None else (hit["name"], mult / hl_mult, 10.0 ** -int(hit["szDecimals"]))


def map_universe(pdx_markets: list[dict], universe: list[dict], only: tuple[str, ...] = ()) -> tuple[list[MarketInfo], list[str]]:
    """Paradex の perp のうち、Hyperliquid の標準の perp に名前が対応するもの。k 付きはどちらも 1000 倍"""
    hl = listed(universe)
    out, miss = [], []
    for x in pdx_perps(pdx_markets, only):
        found = match(*pdx_core(x["base_currency"]), hl)
        if found is None:
            miss.append(x["symbol"])
            continue
        out.append(pdx_market_info(x, *found))
    return out, miss


def premium_rows(universe: list[dict], ctxs: list[dict], now: int) -> list[dict]:
    """資金調達とマークを、Engine.on_bn_premium が読む形 (Binance の premiumIndex と同じ欄) にそろえる。精算は毎時ちょうど"""
    nxt = (now // HOUR_MS + 1) * HOUR_MS
    return [
        {"symbol": u["name"], "markPrice": c["markPx"], "lastFundingRate": c["funding"], "nextFundingTime": nxt}
        for u, c in zip(universe, ctxs) if not u.get("isDelisted") and c.get("markPx")
    ]


class HlConn:
    """Hyperliquid の WebSocket 1 本。on_book(coin, 受信時刻, 買い, 売り)。全部の購読の返事が来てから connected になる"""

    def __init__(self, name: str, coins: list[str], on_book: Callable[[str, int, list, list], None],
                 on_bbo: Callable[[str, int, float, float], None] | None = None) -> None:
        self.coins, self.on_book, self.on_bbo = coins, on_book, on_bbo   # on_bbo(coin, 受信時刻, 買い, 売り) は最良気配が動くたび
        self.status = FeedStatus(name)
        self.late = 0

    def subs(self) -> list[dict]:
        out = [{"type": "l2Book", "coin": c, "fast": True} for c in self.coins]
        return out + [{"type": "bbo", "coin": c} for c in self.coins] if self.on_bbo else out

    def handle(self, raw: str, t: int, pending: set[str]) -> None:
        try:
            msg = json.loads(raw)
            ch, d = msg.get("channel"), msg.get("data")
            if ch == "subscriptionResponse":
                s = d["subscription"]
                pending.discard(s["coin"] if s.get("type") != "bbo" else "bbo " + s["coin"])
                return
            if ch == "bbo":
                bid, ask = d["bbo"]
                if bid and ask and t - int(d["time"]) <= MAX_LAG_MS and self.on_bbo:
                    b, a = float(bid["px"]), float(ask["px"])
                    if 0 < b < a:
                        _call(self.on_bbo, d["coin"], t, b, a)
                return
            if ch == "l2Book":
                book = [[(float(x["px"]), float(x["sz"])) for x in side] for side in d["levels"]]
                coin, stamp = d["coin"], int(d["time"])
            elif ch == "error":
                raise RuntimeError(f"購読の誤り: {d}")
            else:
                return
        except (ValueError, KeyError, TypeError, AttributeError):
            self.status.decode_errors += 1
            return
        if t - stamp > MAX_LAG_MS:
            self.late += 1
            return
        bids, asks = book
        if bids and asks and 0 < bids[0][0] < asks[0][0]:
            _call(self.on_book, coin, t, bids, asks)

    async def run(self, stop: asyncio.Event) -> None:
        retry = _Retry(self.status)
        while not stop.is_set():
            try:
                async with connect(WS, max_size=2**22, open_timeout=20) as ws:
                    subs = self.subs()
                    for s in subs:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": s}))
                    pending, opened = {s["coin"] if s["type"] != "bbo" else "bbo " + s["coin"] for s in subs}, time.monotonic()

                    async def read() -> None:
                        async for msg in ws:
                            t = now_ms()
                            self.status.last_msg = t / 1000
                            self.status.messages += 1
                            self.handle(msg if isinstance(msg, str) else msg.decode(), t, pending)
                            if not pending and not self.status.connected:
                                self.status.connected = True
                                retry.ok()
                            elif pending and time.monotonic() - opened > SUBSCRIBE_TIMEOUT_SEC:
                                raise RuntimeError(f"購読の返事が来ない: {' '.join(sorted(pending))}")

                    await _until(asyncio.create_task(read()), stop, self.status)
            except FeedFatal:
                raise
            except Exception as e:  # noqa: BLE001
                if not stop.is_set():
                    _log(f"{self.status.name}: 切れた: {type(e).__name__}: {e}")
            self.status.connected = False
            if stop.is_set():
                break
            await retry.failed(stop)
