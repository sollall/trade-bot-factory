"""OKX (取引所) の公開 API: 無期限先物 (SWAP) と現物の足・ファンディング・現在価格。

銘柄名は OKX の表記 (先物 DOGE-USDT-SWAP、現物 DOGE-USDT)。鍵は要らない。
tbf/okxlimit (OKX DEX の指値) とは別物。

API の癖 (2026-12-06 に手元から実測):
  - 足は新しい順で返る。`after=<ms>` で「その時刻より古い足」を取る。1 回 300 本まで
  - 足の最後の列 confirm が "0" のものは進行中の足 (混ぜない)
  - 日足は "1D" だと香港時間 (UTC+8) 区切り。UTC 区切りは "1Dutc"
  - ファンディングは多くの銘柄で 8 時間ごと (Hyperliquid は 1 時間ごと)。履歴は直近 3 か月ほどしか無い
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import urlencode

from tbf.core.types import HOUR, TIMEFRAME_MS, Candle, FundingPoint
from tbf.http import Http, request_retrying

BASE_URL = "https://www.okx.com"

BARS = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "4h": "4H", "1d": "1Dutc"}
MAX_CANDLES = 300
MAX_FUNDING = 100
#: ファンディング履歴の流量制限は IP ごとに 2 秒で 10 回。銘柄の多い bot が続けて叩くと踏むので間を空ける (秒)
FUNDING_GAP_SEC = 0.25


async def _get(http: Http, base_url: str, path: str, params: dict) -> list:
    url = f"{base_url.rstrip('/')}{path}?{urlencode(params)}"
    status, text = await request_retrying(http, "GET", url)
    if status != 200:
        raise RuntimeError(f"okx {path}: HTTP {status} {text[:200]}")
    body = json.loads(text)
    if str(body.get("code")) != "0":
        raise RuntimeError(f"okx {path}: code {body.get('code')} {str(body.get('msg'))[:200]}")
    return body.get("data") or []


def _inst_type(symbol: str) -> str:
    return "SWAP" if symbol.endswith("-SWAP") else "SPOT"


async def fetch_candles(
    http: Http, symbol: str, timeframe: str, start: int, end: int, base_url: str = BASE_URL
) -> list[Candle]:
    """確定足だけ、古い順で返す。end から過去へさかのぼって取る"""
    tf = TIMEFRAME_MS[timeframe]
    out: dict[int, Candle] = {}
    cursor = end
    while cursor > start:
        rows = await _get(
            http, base_url, "/api/v5/market/history-candles",
            {"instId": symbol, "bar": BARS[timeframe], "after": cursor, "limit": min(MAX_CANDLES, (cursor - start) // tf + 1)},
        )
        if not rows:
            break
        for r in rows:
            t = int(r[0])
            if len(r) > 8 and r[8] != "1":
                continue
            # 出来高は 7 列目 (通貨建て。先物の 6 列目は枚数)
            out[t] = Candle(t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6] if len(r) > 6 else r[5]))
        oldest = min(int(r[0]) for r in rows)
        if oldest >= cursor:
            break
        cursor = oldest
    return [out[t] for t in sorted(out) if start <= t and t + tf <= end]


async def fetch_funding(
    http: Http, symbol: str, start: int, end: int, base_url: str = BASE_URL, gap_sec: float = FUNDING_GAP_SEC
) -> list[FundingPoint]:
    """古い順。rate は 1 回の受け払いぶん (8 時間ごとの銘柄なら 8 時間ぶん)"""
    out: dict[int, FundingPoint] = {}
    cursor = end + 1
    while cursor > start:
        if gap_sec > 0:
            await asyncio.sleep(gap_sec)
        rows = await _get(
            http, base_url, "/api/v5/public/funding-rate-history",
            {"instId": symbol, "after": cursor, "limit": MAX_FUNDING},
        )
        if not rows:
            break
        for r in rows:
            t = (int(r["fundingTime"]) + HOUR // 2) // HOUR * HOUR
            rate = r.get("realizedRate") or r.get("fundingRate") or 0
            out[t] = FundingPoint(t, float(rate), 0.0)
        oldest = min(int(r["fundingTime"]) for r in rows)
        if oldest >= cursor:
            break
        cursor = oldest
    return [out[t] for t in sorted(out) if start <= t <= end]


@dataclass
class OkxMarket:
    http: Http
    base_url: str = BASE_URL
    funding_gap_sec: float = FUNDING_GAP_SEC

    async def prices(self, symbols: list[str]) -> dict[str, float]:
        """直近の約定値。銘柄がいくつあっても、種類 (先物 / 現物) ごとに 1 回で全銘柄ぶん取る"""
        out: dict[str, float] = {}
        want = set(symbols)
        for inst_type in sorted({_inst_type(s) for s in symbols}):
            for row in await _get(self.http, self.base_url, "/api/v5/market/tickers", {"instType": inst_type}):
                if row.get("instId") in want and row.get("last"):
                    out[row["instId"]] = float(row["last"])
        return out

    async def recent(self, symbol: str, timeframe: str, count: int, now: int) -> list[Candle]:
        tf = TIMEFRAME_MS[timeframe]
        return (await fetch_candles(self.http, symbol, timeframe, now - (count + 2) * tf, now, self.base_url))[-count:]

    async def history(self, symbol: str, timeframe: str, start: int, end: int) -> list[Candle]:
        return await fetch_candles(self.http, symbol, timeframe, start, end, self.base_url)

    async def funding(self, symbol: str, start: int, end: int) -> list[FundingPoint]:
        if _inst_type(symbol) != "SWAP":
            return []
        return await fetch_funding(self.http, symbol, start, end, self.base_url, self.funding_gap_sec)
