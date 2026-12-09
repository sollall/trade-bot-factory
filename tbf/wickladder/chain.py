"""
チェーンからの読み取り (プールの情報・今の値段・Swap のログ)。読むだけで、tx は送らない。

Uniswap V3 型のプール (Uniswap V3・PancakeSwap V3・Aerodrome Slipstream) を扱う。
値段は「アルト 1 枚あたりのクオート」(人が読む単位) に直して返す。
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any, Optional

from tbf.http import UrllibHttp, request_retrying
from tbf.onchain.abi import decode_string, decode_words, encode_call
from tbf.onchain.keccak import keccak256
from tbf.onchain.rpc import Call, Rpc, RpcError

# Uniswap V3 プールの Swap
V3_SWAP_TOPIC = "0x" + keccak256(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
# PancakeSwap V3 プールの Swap (Uniswap V3 と同じ並びの後ろに、運営の取り分が 2 つ付く)
PANCAKE_V3_SWAP_TOPIC = "0x" + keccak256(b"Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)").hex()

LN_TICK = math.log(1.0001)
Q96 = 2**96
# 公開 RPC はバッチの件数に上限があるので、小分けにして投げる
BATCH_SIZE = 10


class RetryHttp:
    """公開 RPC は時々固まる・流量制限を返すので、少し待って取り直す (読み取りだけなので何度投げても同じ)"""

    def __init__(self, inner: UrllibHttp, tries: int = 3) -> None:
        self.inner = inner
        self.tries = tries

    async def request(self, method, url, headers=None, body=None):
        for i in range(self.tries):
            try:
                return await request_retrying(self.inner, method, url, headers, body)
            except OSError:  # タイムアウト・接続切れ
                if i == self.tries - 1:
                    raise
                await asyncio.sleep(1.0 + i)


@dataclass(frozen=True)
class PoolInfo:
    address: str
    # クオート (USDC など) が token0 か。値段の向きを決める
    quote_is_token0: bool
    # 手数料 (100 万分率)
    fee: int
    # 生の値段 (最小単位どうしの比) を人が読む値段に直す倍率 = 10^(アルトの桁 - クオートの桁)
    price_scale: float
    quote_decimals: int
    quote_symbol: str = "QUOTE"
    alt_symbol: str = "ALT"

    def price(self, sqrt_price: int) -> float:
        """sqrtPriceX96 を「アルト 1 枚あたりのクオート」に直す"""
        raw = (sqrt_price / Q96) ** 2
        return (1 / raw if self.quote_is_token0 else raw) * self.price_scale


@dataclass(frozen=True)
class SwapEvent:
    block: int
    ts: float
    tx: str
    log_index: int
    sqrt_price: int
    # このスワップで動いたクオートの量 (人が読む単位、符号なし)
    quote_amount: float = 0.0


def _signed(word: int) -> int:
    return word - (1 << 256) if word >> 255 else word


def _addr(word: int) -> str:
    return "0x" + (word & ((1 << 160) - 1)).to_bytes(20, "big").hex()


def _call(to: str, fn: str) -> Call:
    return Call("eth_call", [{"to": to, "data": encode_call(f"{fn}()", [], [])}, "latest"])


def _ok(res: Any) -> bool:
    return isinstance(res, str) and len(res) >= 66


async def _batch(rpc: Rpc, calls: list[Call]) -> list[Any]:
    out: list[Any] = []
    for i in range(0, len(calls), BATCH_SIZE):
        out.extend(await rpc.batch(calls[i : i + BATCH_SIZE]))
    return out


async def load_pool(rpc: Rpc, name: str, address: str, quote: str) -> PoolInfo:
    """プールのトークン・手数料と、トークンの桁・記号を読む"""
    res = await _batch(rpc, [_call(address, fn) for fn in ("token0", "token1", "fee")])
    if not all(_ok(r) for r in res):
        raise ValueError(f"{name}: {address} は Uniswap V3 型のプールとして読めない")
    t0, t1 = _addr(decode_words(res[0])[0]), _addr(decode_words(res[1])[0])
    fee = decode_words(res[2])[0]
    if quote not in (t0, t1):
        raise ValueError(f"{name}: quote {quote} がプールのトークン ({t0}, {t1}) のどちらでもない")
    alt = t1 if quote == t0 else t0
    meta = await _batch(rpc, [_call(quote, "decimals"), _call(alt, "decimals"), _call(quote, "symbol"), _call(alt, "symbol")])
    if not _ok(meta[0]) or not _ok(meta[1]):
        raise ValueError(f"{name}: トークンの decimals が読めない")
    qd, ad = decode_words(meta[0])[0], decode_words(meta[1])[0]
    sym = [decode_string(m) if _ok(m) else "?" for m in meta[2:]]
    return PoolInfo(
        address=address, quote_is_token0=quote == t0, fee=fee, price_scale=10.0 ** (ad - qd),
        quote_decimals=qd, quote_symbol=sym[0], alt_symbol=sym[1],
    )


async def slot0_prices(rpc: Rpc, pools: list[PoolInfo]) -> list[float]:
    """今の値段 (slot0 の sqrtPriceX96 から)"""
    res = await _batch(rpc, [_call(p.address, "slot0") for p in pools])
    if not all(_ok(r) for r in res):
        raise ValueError("slot0 が読めない")
    return [p.price(decode_words(r)[0]) for p, r in zip(pools, res)]


async def head(rpc: Rpc) -> int:
    return int(await rpc.call("eth_blockNumber"), 16)


async def block_ts(rpc: Rpc, block: int) -> float:
    b = await rpc.call("eth_getBlockByNumber", [hex(block), False])
    if not b:
        raise RpcError(f"block {block} not found")
    return float(int(b["timestamp"], 16))


async def fetch_swaps(rpc: Rpc, pool: PoolInfo, frm: int, to: int) -> list[SwapEvent]:
    """frm..to (両端を含む) のブロックの Swap を、起きた順に返す"""
    logs = await rpc.call(
        "eth_getLogs",
        [{"address": pool.address, "topics": [[V3_SWAP_TOPIC, PANCAKE_V3_SWAP_TOPIC]], "fromBlock": hex(frm), "toBlock": hex(to)}],
    )
    logs = [lg for lg in logs if not lg.get("removed")]
    if not logs:
        return []
    # ログに時刻が付かない RPC では、範囲の両端のブロックの時刻から按分する
    span: Optional[tuple[float, float]] = None
    if any("blockTimestamp" not in lg for lg in logs):
        span = (await block_ts(rpc, frm), await block_ts(rpc, to))
    out = []
    for lg in logs:
        w = decode_words(lg.get("data", "0x"))
        if len(w) < 5 or w[2] == 0:
            continue
        block = int(lg["blockNumber"], 16)
        if "blockTimestamp" in lg:
            ts = float(int(lg["blockTimestamp"], 16))
        else:
            ts = span[0] + (span[1] - span[0]) * (block - frm) / max(1, to - frm)
        quote_raw = abs(_signed(w[0] if pool.quote_is_token0 else w[1]))
        out.append(
            SwapEvent(
                block=block, ts=ts, tx=lg["transactionHash"], log_index=int(lg["logIndex"], 16),
                sqrt_price=w[2], quote_amount=quote_raw / 10**pool.quote_decimals,
            )
        )
    out.sort(key=lambda e: (e.block, e.log_index))
    return out
