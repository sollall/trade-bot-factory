"""
OKX DEX の Intent 注文 API (v6)。仕様は https://web3.okx.com/onchainos/dev-docs/trade/dex-intent-reference
(2026-12-05 に読んだもの)。古い指値 API (/api/v5/dex/aggregator/limit-order/...) は 404 を返すので使わない
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from tbf.http import Http

BASE_URL = "https://web3.okx.com"
PREFIX = "/api/v6/dex/aggregator"

# intent/order-status の status (数値)
FILLED = 1
#: まだ結果が出ていない (0: 決済中、3: 受付済み、5: オークション中)
PENDING = (0, 3, 5)
#: 約定せずに終わった。もう一度出してよい (-7: 期限切れ、-1: オークションで決まらず)
RETRYABLE = (-7, -1)
#: 人が見るまで出し直さない (-6: 残高か承認が足りない、-2: 取り消し済み)
STOPPED = (-6, -2)
STATUS_TEXT = {
    1: "約定",
    0: "決済中",
    3: "受付済み",
    5: "オークション中",
    -1: "約定せず (オークションで決まらなかった)",
    -2: "取り消し済み",
    -6: "無効 (残高か承認が足りない)",
    -7: "期限切れ",
}


class OkxError(Exception):
    def __init__(self, code: str, msg: str) -> None:
        super().__init__(f"OKX {code}: {msg}")
        self.code, self.msg = code, msg


@dataclass(frozen=True)
class Credentials:
    api_key: str
    secret_key: str
    passphrase: str


def sign_request(secret_key: str, timestamp: str, method: str, path_with_query: str, body: str = "") -> str:
    """OK-ACCESS-SIGN = Base64(HMAC-SHA256(timestamp + METHOD + パス(?クエリ付き) + 本文))"""
    digest = hmac.new(secret_key.encode(), (timestamp + method + path_with_query + body).encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def iso_timestamp(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"


class OkxDex:
    def __init__(
        self,
        http: Http,
        creds: Credentials,
        min_interval_sec: float = 1.1,
        clock: Callable[[], float] = time.time,
        base_url: str = BASE_URL,
    ) -> None:
        self.http, self.creds, self.clock, self.base_url = http, creds, clock, base_url
        # お試しの API キーは 1 秒に 1 回まで。続けて投げるときは間を空ける
        self.min_interval_sec = min_interval_sec
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def _call(self, method: str, path: str, params: Optional[dict] = None, body: Optional[dict] = None) -> Any:
        full = PREFIX + path
        if params:
            full += "?" + urlencode(params)
        raw = json.dumps(body, separators=(",", ":")) if body is not None else ""
        async with self._lock:
            wait = self._last + self.min_interval_sec - self.clock()
            if wait > 0:
                await asyncio.sleep(wait)
            ts = iso_timestamp(self.clock())
            headers = {
                "OK-ACCESS-KEY": self.creds.api_key,
                "OK-ACCESS-SIGN": sign_request(self.creds.secret_key, ts, method, full, raw),
                "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self.creds.passphrase,
            }
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                status, text = await self.http.request(method, self.base_url + full, headers, raw if body is not None else None)
            finally:
                self._last = self.clock()
        try:
            res = json.loads(text)
        except ValueError:
            raise OkxError(str(status), text[:200]) from None
        if str(res.get("code")) != "0":
            raise OkxError(str(res.get("code")), str(res.get("msg") or res.get("error_message") or text[:200]))
        return res.get("data")

    @staticmethod
    def _one(data: Any) -> dict:
        """data は配列のことも、そのままのオブジェクトのこともある"""
        if isinstance(data, list):
            if not data:
                raise OkxError("empty", "data が空")
            return data[0]
        return data or {}

    async def intent_quote(
        self, chain: int, sell: str, buy: str, sell_raw: int, wallet: str, slippage_percent: str, expiration_sec: int
    ) -> dict:
        """Intent 注文の見積もり。返り値の signData が、そのまま署名する中身になる"""
        params = {
            "chainIndex": str(chain),
            "amount": str(sell_raw),
            "swapMode": "exactIn",
            "fromTokenAddress": sell,
            "toTokenAddress": buy,
            "mode": "intent",
            "userWalletAddress": wallet,
            "slippagePercent": slippage_percent,
            "expiration": str(expiration_sec),
        }
        return self._one(await self._call("GET", "/quote", params))

    async def quote(self, chain: int, sell: str, buy: str, sell_raw: int) -> dict:
        """ふつうのスワップの見積もり (mode を付けない)。見るだけで、署名も注文もしない (tbf/wickprobe が使う)"""
        params = {
            "chainIndex": str(chain),
            "amount": str(sell_raw),
            "swapMode": "exactIn",
            "fromTokenAddress": sell,
            "toTokenAddress": buy,
        }
        return self._one(await self._call("GET", "/quote", params))

    async def swap(self, chain: int, sell: str, buy: str, sell_raw: int, wallet: str, slippage_percent: str) -> dict:
        """スワップの取引を作ってもらう (tbf/okxlimit/solana.py)。返り値の tx.data が、自分で署名して送る取引。
        手数料の行 (feePercent など) は付けない。作るだけで、送られはしない"""
        params = {
            "chainIndex": str(chain),
            "amount": str(sell_raw),
            "swapMode": "exactIn",
            "fromTokenAddress": sell,
            "toTokenAddress": buy,
            "slippagePercent": slippage_percent,
            "userWalletAddress": wallet,
        }
        return self._one(await self._call("GET", "/swap", params))

    async def create_order(self, chain: int, quote: dict, signature: str) -> str:
        """署名した注文を出す。値は見積もりの signData.message のまま渡す (変えると署名と合わなくなる)"""
        m = quote["signData"]["message"]
        body = {
            "chainIndex": str(chain),
            "fromTokenAddress": m["fromTokenAddress"],
            "toTokenAddress": m["toTokenAddress"],
            "fromTokenAmount": str(m["fromTokenAmount"]),
            "toTokenAmount": str(m["toTokenAmount"]),
            "userWalletAddress": m["owner"],
            "validTo": int(m["validTo"]),
            "swapReceiverAddress": m["receiver"],
            "quoteId": str(quote["quoteId"]),
            "appData": m["appData"],
            "signingScheme": "eip712",
            "signature": signature,
        }
        if m.get("commissionInfos"):
            body["commissionInfos"] = m["commissionInfos"]
        uid = self._one(await self._call("POST", "/intent/create-order", body=body)).get("orderUid")
        if not uid:
            raise OkxError("no-uid", "orderUid が返ってこなかった")
        return uid

    async def order_status(self, order_uid: str) -> dict:
        return self._one(await self._call("GET", "/intent/order-status", {"orderUid": order_uid}))

    async def cancel_signdata(self, wallet: str, order_uid: str) -> dict:
        data = self._one(await self._call("POST", "/intent/cancel-signdata", body={"userWalletAddress": wallet, "orderUid": order_uid}))
        return data["signData"]

    async def cancel_order(self, wallet: str, order_uid: str, signature: str) -> dict:
        body = {"userWalletAddress": wallet, "orderUid": order_uid, "signingScheme": "eip712", "signature": signature}
        return self._one(await self._call("POST", "/intent/cancel-order", body=body))

    async def approve_tx(self, chain: int, token: str, amount_raw: int) -> dict:
        """トークンの承認 (approve) の tx の中身。送るのは人間 (このツールは tx を送らない)"""
        params = {"chainIndex": str(chain), "tokenContractAddress": token, "approveAmount": str(amount_raw)}
        return self._one(await self._call("GET", "/approve-transaction", params))
