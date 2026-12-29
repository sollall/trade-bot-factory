"""プールの見積もり。1 回の eth_call (Multicall3) で全プールを同じブロックの状態で読む。tx は作らないし送らない。"""

from __future__ import annotations

import http.client
import json
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

from tbf.onchain.abi import decode_words, encode_call

MC3 = "0xca11bde05977b3631167028862be2a173976ca11"
BALANCER = "0xba12222222228d8ba445958a75a0704d566bf2c8"
# v3 型のプール用の計算コード (56 バイト)。eth_call の間だけ SIM に置いた扱いにする (state override。チェーンには何も書かない)。
# プールの swap を呼び、コールバックで受け渡し量を読んで巻き戻す。フォーク (PancakeSwap / Aerodrome / Camelot) でも同じに使える。
SIM = "0x0000000000000000000000000000000000000bee"
SIM_CODE = "0x60003560e01c602b5760203603806020600037600060008260006000600035"
SIM_CODE += "5af13d600060003e3d6000f35b6040600460003760406000fd"
MIN_SQRT, MAX_SQRT = 4295128740, 1461446703485210103287273052203988822378723970341
KINDS = ("v3", "curve", "curve2", "sol", "bal")


class RpcError(RuntimeError):
    def __init__(self, msg: str, refused: bool = False) -> None:
        super().__init__(msg)
        self.refused = refused  # つながったが、ノードが計算を断った (まとめすぎでガス上限に当たったときなど)


def _w(v: int) -> str:
    return f"{v:064x}"


def _signed(v: int) -> int:
    return v - (1 << 256) if v >> 255 else v


@dataclass(frozen=True)
class Route:
    """pool で quote トークン (払う側) を使って asset (割安を狙う側) を買う向き"""

    chain: str
    pool: str
    kind: str
    asset: str  # 表示名
    quote: str
    asset_addr: str
    quote_addr: str
    asset_dec: int
    quote_dec: int
    asset_i: int  # プール内での番号 (0 / 1)
    unit: str  # ETH / BTC

    @property
    def key(self) -> str:
        return f"{self.chain}:{self.pool}:{self.asset}/{self.quote}"

    def encode(self, side: str, amount: float) -> tuple[str, str]:
        """side: buy = quote を amount 払う / sell = asset を amount 売る"""
        buy = side == "buy"
        src, dst = (self.quote_addr, self.asset_addr) if buy else (self.asset_addr, self.quote_addr)
        i = 1 - self.asset_i if buy else self.asset_i
        n = self.raw(side, amount)
        if self.kind == "v3":
            data = encode_call(
                "swap(address,bool,int256,uint160,bytes)",
                ["address", "bool", "uint256", "uint256", "uint256", "uint256"],
                [SIM, i == 0, n, MIN_SQRT if i == 0 else MAX_SQRT, 0xA0, 0],
            )
            return SIM, "0x" + _w(int(self.pool, 16)) + data[2:]
        if self.kind == "curve":
            return self.pool, encode_call("get_dy(int128,int128,uint256)", ["uint256"] * 3, [i, 1 - i, n])
        if self.kind == "curve2":
            return self.pool, encode_call("get_dy(uint256,uint256,uint256)", ["uint256"] * 3, [i, 1 - i, n])
        if self.kind == "sol":
            return self.pool, encode_call("getAmountOut(uint256,address)", ["uint256", "address"], [n, src])
        head = encode_call("queryBatchSwap(uint8,(bytes32,uint256,uint256,uint256,bytes)[],address[],(address,bool,address,bool))", [], [])
        me = _w(int(MC3, 16))
        body = [_w(0), _w(0xE0), _w(0x1E0), me, _w(0), me, _w(0)]
        body += [_w(1), _w(0x20), self.pool[2:], _w(0), _w(1), _w(n), _w(0xA0), _w(0)]
        body += [_w(2), _w(int(src, 16)), _w(int(dst, 16))]
        return BALANCER, head + "".join(body)

    def raw(self, side: str, amount: float) -> int:
        return int(amount * 10 ** (self.quote_dec if side == "buy" else self.asset_dec))

    def decode(self, side: str, amount: float, ok: bool, data: str) -> Optional[float]:
        """受け取る量。プールの在庫が足りず全量を通せないときは None"""
        w = decode_words(data)
        dec = self.asset_dec if side == "buy" else self.quote_dec
        if self.kind == "v3":
            if len(w) != 2:
                return None
            i = (1 - self.asset_i) if side == "buy" else self.asset_i
            got, paid = -_signed(w[1 - i]), _signed(w[i])
            return got / 10**dec if paid == self.raw(side, amount) and got > 0 else None
        if not ok or not w:
            return None
        out = -_signed(w[3]) if self.kind == "bal" and len(w) >= 4 else 0 if self.kind == "bal" else w[0]
        return out / 10**dec if out > 0 else None


def encode_multicall(calls: list[tuple[str, str]]) -> str:
    """Multicall3.aggregate3((address,bool,bytes)[])。1 つ失敗しても残りは返る"""
    heads, bodies, off = [], [], 32 * len(calls)
    for to, data in calls:
        d = data[2:]
        n = len(d) // 2
        b = _w(int(to, 16)) + _w(1) + _w(0x60) + _w(n) + d.ljust((n + 31) // 32 * 64, "0")
        heads.append(_w(off))
        bodies.append(b)
        off += len(b) // 2
    return encode_call("aggregate3((address,bool,bytes)[])", ["uint256", "uint256"], [0x20, len(calls)]) + "".join(heads + bodies)


def decode_multicall(result: str) -> list[tuple[bool, str]]:
    r = result[2:]

    def at(i: int) -> int:
        return int(r[2 * i : 2 * i + 64], 16)

    out = []
    for i in range(at(32)):
        b = 64 + at(64 + 32 * i)
        n = at(b + 64)
        out.append((bool(at(b)), "0x" + r[2 * (b + 96) : 2 * (b + 96 + n)]))
    return out


@dataclass
class Snapshot:
    ts: int  # ブロックの時刻
    out: list[Optional[float]]


@dataclass
class Chain:
    name: str
    rpcs: list[str]
    archive_rpcs: list[str] = field(default_factory=list)
    timeout: float = 8.0
    max_age: float = 180.0  # 最新のはずのブロックがこれより古ければ、その接続先は使わない
    batch: int = 25  # 1 回の eth_call に入れる見積もりの数 (ノードのガス上限に当たらない大きさ)
    errors: int = 0

    def _post(self, urls: list[str], method: str, params: list) -> object:
        err, refused = "no rpc", False
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        for url in list(urls):
            try:
                req = urllib.request.Request(url, body, {"content-type": "application/json", "user-agent": "trade-bot-factory"})
                with urllib.request.urlopen(req, timeout=self.timeout) as res:
                    r = json.load(res)
                if not isinstance(r, dict):
                    raise ValueError("JSON の形が違う")
                if r.get("result") not in (None, "0x"):
                    return r["result"]
                err, refused = str(r.get("error"))[:200], True
            except (OSError, ValueError, http.client.HTTPException) as e:  # HTTPError / URLError / timeout / 途中切れ / 壊れた JSON
                err = repr(e)[:200]
                if urls is self.archive_rpcs and len(urls) > 1:  # 応答しない接続先を毎回待たないよう、後ろへ回す
                    self.archive_rpcs = urls = [u for u in urls if u != url] + [url]
            self.errors += 1
        raise RpcError(f"{self.name}: {err}", refused)

    def head(self) -> int:
        return self._int(self._post(self.rpcs, "eth_blockNumber", []))

    def _int(self, v: object) -> int:
        try:
            return int(str(v), 16)
        except ValueError as err:
            raise RpcError(f"{self.name}: 数字が読めない ({str(v)[:40]})") from err

    def base_fee(self, block: Optional[int] = None) -> float:
        """基本料 (gwei)。eth_call の中の BASEFEE は 0 になるので、ブロックの情報から読む"""
        urls = self.rpcs if block is None else (self.archive_rpcs or self.rpcs)
        b = self._post(urls, "eth_getBlockByNumber", ["latest" if block is None else hex(block), False])
        if not isinstance(b, dict) or "baseFeePerGas" not in b:
            raise RpcError(f"{self.name}: 基本料が読めない")
        return self._int(b["baseFeePerGas"]) / 1e9

    def block_at(self, ts: float, tolerance: float, near: Optional[int] = None) -> int:
        """その時刻のブロック番号。間隔はチェーンの更新で変わる (Base は 2 秒から 0.2 秒になった) ので、毎回測って寄せる"""
        b = near or self.head()
        t = self.read([], b).ts
        b2 = b - 2000
        sec = max((t - self.read([], b2).ts) / 2000, 0.01)
        for _ in range(12):
            if abs(t - ts) <= tolerance:
                return b
            # 直近だけ間隔が短いとき、古い日を探して Multicall の無い初期ブロックまで飛ばない。
            nb = max(1, b // 2, b - round((t - ts) / sec))
            nt = self.read([], nb).ts
            if nb != b and nt != t:
                sec = max((t - nt) / (b - nb), 0.01)
            b, t = nb, nt
        raise RpcError(f"{self.name}: {ts} のブロックが見つからない")

    def read(self, quotes: list[tuple[Route, str, float]], block: Optional[int] = None) -> Snapshot:
        """見積もりをまとめて読む。分割したときも同じブロックに固定する"""
        urls = self.rpcs if block is None else (self.archive_rpcs or self.rpcs)
        tag = "latest" if block is None else hex(block)
        live = block is None
        if live and len(quotes) > 1:
            block = self.head()
            tag = hex(block)
        ts, out = 0, []
        for k in range(0, max(len(quotes), 1), self.batch):
            t, part = self._part(urls, tag, quotes[k : k + self.batch])
            ts = max(ts, t)
            out += part
        if live and time.time() - ts > self.max_age:
            self.rpcs = self.rpcs[1:] + self.rpcs[:1]  # 次は別の接続先から
            raise RpcError(f"{self.name}: 最新のブロックが {time.time() - ts:.0f} 秒前のまま")
        return Snapshot(ts, out)

    def call_many(self, calls: list[tuple[str, str]], block: Optional[int] = None) -> list[tuple[bool, str]]:
        """見積もり以外の読み取りをまとめて行う"""
        urls = self.rpcs if block is None else (self.archive_rpcs or self.rpcs)
        raw = self._post(urls, "eth_call", [{"to": MC3, "data": encode_multicall(calls)}, "latest" if block is None else hex(block)])
        try:
            res = decode_multicall(str(raw))
        except (ValueError, IndexError) as err:
            raise RpcError(f"{self.name}: 応答が読めない ({err})") from err
        if len(res) != len(calls):
            raise RpcError(f"{self.name}: 応答の件数が合わない")
        return res

    def _part(self, urls: list[str], tag: str, part: list[tuple[Route, str, float]]) -> tuple[int, list[Optional[float]]]:
        calls = [(MC3, encode_call("getCurrentBlockTimestamp()", [], []))] + [r.encode(side, amt) for r, side, amt in part]
        try:
            raw = self._post(urls, "eth_call", [{"to": MC3, "data": encode_multicall(calls)}, tag, {SIM: {"code": SIM_CODE}}])
        except RpcError as err:
            if not err.refused or len(part) < 2:
                raise
            m = len(part) // 2  # まとめすぎで断られたら、半分ずつ読む
            (t, a), (_, b) = self._part(urls, tag, part[:m]), self._part(urls, tag, part[m:])
            return t, a + b
        try:
            res = decode_multicall(str(raw))
            if len(res) != len(calls) or not res[0][0]:
                raise ValueError("件数が合わない")
            return decode_words(res[0][1])[0], [r.decode(side, amt, ok, data) for (r, side, amt), (ok, data) in zip(part, res[1:])]
        except (ValueError, IndexError) as err:
            raise RpcError(f"{self.name}: 応答が読めない ({err})") from err
