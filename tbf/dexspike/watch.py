"""
OKX DEX の 1 秒足を REST で数十秒ごとにまとめて取り、1 秒で大きく動いた瞬間を拾って記録する。発注はしない (見るだけ)。

拾う条件 (どれか 1 つ):
  - 1 本の 1 秒足の中で 高値 / 安値 - 1 >= threshold %
  - 前の 1 秒足の終値から、この足の高値か安値までの差 >= threshold %

取り方: GET /api/v6/dex/market/candles?bar=1s で直近の 1 秒足を何十本かまとめて取り、確定した足 (confirm=1) のうち
まだ見ていないものだけを順に流す。1 回で POLL_SEC 秒より多く取るので、間の 1 秒足も取りこぼさない。
仕様は https://web3.okx.com/onchainos/dev-docs/market/market-candlesticks (2026-12-10 に読んだもの)。
WebSocket (dex-token-candle1s) は Market API の有料プラン (月 99 ドルから) が無いと 60036 で断られるのでやめた。
無料枠は Basic API が月 10 万回。30 秒ごとなら月 9 万回ほどで収まる (https://web3.okx.com/onchainos/dev-docs/market/market-api-fee)。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from tbf.http import Http
from tbf.okxlimit.client import iso_timestamp, sign_request

BASE_URL = "https://web3.okx.com"
CANDLES_PATH = "/api/v6/dex/market/candles"
PAXG = "1:0x45804880de22913dafe09f4980848ece6ecbaf78"
#: Solana の wSOL (包んだ SOL)。Solana のチェーン番号は 501
WSOL = "501:So11111111111111111111111111111111111111112"
_BASE58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_EVM = re.compile(r"0x[0-9a-fA-F]{40}")
#: 何秒ごとに取りに行くか。無料枠 (月 10 万回) に収めるには 27 秒以上
POLL_SEC = 30.0
#: 1 回に取れる本数の上限 (OKX の決まり)
MAX_LIMIT = 299
#: 失敗が続いたときに待つ最長 (秒)。無料枠を失敗で食い潰さないように、続くほど間を空ける
MAX_BACKOFF_SEC = 600.0
#: Grafana (Prometheus は 1 分に 1 回集める) に出す「直近の窓」の長さ。1 分の中の 1 秒のヒゲを取りこぼさないように
WINDOW_SEC = 60
#: Grafana の表に出す、拾った瞬間の件数
RECENT_SPIKES = 50


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


@dataclass
class Candle:
    ts: int  # 足の始まり (ミリ秒)
    o: float
    h: float
    l: float
    c: float
    vol_usd: float

    @classmethod
    def from_row(cls, r: list) -> "Candle":
        """REST の 1 行: [ts, o, h, l, c, vol, volUsd, confirm] (どれも文字列)"""
        return cls(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6] or 0) if len(r) > 6 else 0.0)

    def row(self) -> dict:
        return {"ts": self.ts, "o": self.o, "h": self.h, "l": self.l, "c": self.c, "volUsd": self.vol_usd}


def spike(c: Candle, prev_close: Optional[float]) -> Optional[dict]:
    """1 秒でどれだけ動いたか (%)。range = 足の中の幅、up / down = 前の終値から高値・安値まで"""
    if c.l <= 0:
        return None
    out = {"range": (c.h / c.l - 1) * 100}
    if prev_close:
        out["up"] = (c.h / prev_close - 1) * 100
        out["down"] = (c.l / prev_close - 1) * 100
    return out


def biggest(m: dict) -> float:
    return max(m["range"], m.get("up", 0), -m.get("down", 0))


def hit(m: dict, threshold: float) -> bool:
    return biggest(m) >= threshold


class Recorder:
    """1 秒足は同じ ts で何度も届く (confirm=0 が途中、1 が確定)。ts が変わった時点で前の足を確定として扱う"""

    def __init__(
        self, out_dir: Path, name: str, threshold: float, save_candles: bool = True, now: Callable[[], float] = time.time
    ) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        self.candles_path = out_dir / f"{name}_1s.jsonl"
        self.spikes_path = out_dir / f"{name}_spikes.jsonl"
        self.threshold = threshold
        self.save_candles = save_candles
        self.now = now
        self.cur: Optional[Candle] = None
        self.prev_close: Optional[float] = None
        self.n = 0
        self.n_spikes = 0
        self.max_range = 0.0
        self.last_price: Optional[float] = None
        self.last_candle_at: Optional[float] = None
        # 直近 WINDOW_SEC 秒の確定した足と、その動き。Grafana には窓の中の最大を出す
        self.window: deque[tuple[Candle, dict]] = deque()
        # 拾った瞬間。再起動しても続くように、記録のファイルから読み直す
        self.recent: deque[dict] = deque(maxlen=RECENT_SPIKES)
        self.spikes_total = 0
        if self.spikes_path.exists():
            for line in self.spikes_path.read_text().splitlines():
                if line.strip():
                    self.spikes_total += 1
                    self.recent.append({"seq": self.spikes_total, **json.loads(line)})

    def push(self, c: Candle, confirmed: bool) -> None:
        if self.cur is not None and c.ts != self.cur.ts:
            self._close(self.cur)
        self.cur = c
        self.last_price = c.c
        self.last_candle_at = self.now()
        if confirmed:
            self._close(c)
            self.cur = None

    def flush(self) -> None:
        if self.cur is not None:
            self._close(self.cur)
            self.cur = None

    def windowed(self) -> list[tuple[Candle, dict]]:
        """直近 WINDOW_SEC 秒に確定した足 (古いものは捨てる)"""
        cut = (self.now() - WINDOW_SEC) * 1000
        while self.window and self.window[0][0].ts < cut:
            self.window.popleft()
        return list(self.window)

    def _close(self, c: Candle) -> None:
        m = spike(c, self.prev_close)
        self.prev_close = c.c
        self.n += 1
        if self.save_candles:
            with self.candles_path.open("a") as f:
                f.write(json.dumps(c.row()) + "\n")
        if m is None:
            return
        self.window.append((c, m))
        self.max_range = max(self.max_range, biggest(m))
        if hit(m, self.threshold):
            self.n_spikes += 1
            self.spikes_total += 1
            moves = "  ".join(f"{k} {v:+.2f}%" for k, v in m.items())
            when = time.strftime("%H:%M:%S", time.localtime(c.ts / 1000))
            _log(f"動いた {when}  o {c.o:.4f} h {c.h:.4f} l {c.l:.4f} c {c.c:.4f}  {moves}  ${c.vol_usd:,.0f}")
            row = {**c.row(), **{k: round(v, 4) for k, v in m.items()}}
            self.recent.append({"seq": self.spikes_total, **row})
            with self.spikes_path.open("a") as f:
                f.write(json.dumps(row) + "\n")


class Status:
    """Grafana に出すための、取れ具合"""

    def __init__(self, token: str, threshold: float, configured: bool) -> None:
        self.token = token
        self.threshold = threshold
        self.configured = configured
        #: 最後に取りに行ったときに取れたか
        self.connected = False
        #: 起動してから取れなかった回数
        self.reconnects = 0


class OkxError(Exception):
    pass


def valid_token(token: str) -> bool:
    """チェーン番号:コントラクト。0x... (Ethereum など) か、Solana のミントのアドレス (base58)"""
    chain, _, addr = token.partition(":")
    return chain.isdigit() and bool(_EVM.fullmatch(addr) or _BASE58.fullmatch(addr))


def candles_query(token: str, limit: int) -> str:
    chain, addr = token.split(":", 1)
    # 0x... は小文字にそろえる。Solana のアドレスは大文字と小文字で別物なので、そのまま送る
    if addr.startswith("0x"):
        addr = addr.lower()
    q = {"chainIndex": chain, "tokenContractAddress": addr, "bar": "1s", "limit": str(limit)}
    return CANDLES_PATH + "?" + urlencode(q)


def fetch_limit(poll_sec: float) -> int:
    """1 回に取る本数。間隔の 2 倍 + 余り。遅れても重なるように"""
    return max(10, min(MAX_LIMIT, int(poll_sec * 2) + 10))


async def fetch_candles(http: Http, creds: list[str], token: str, limit: int, now: float) -> list[tuple[Candle, bool]]:
    """直近の 1 秒足を古い順に。(足, 確定しているか)"""
    path = candles_query(token, limit)
    ts = iso_timestamp(now)
    api_key, secret, passphrase = creds
    headers = {
        "OK-ACCESS-KEY": api_key,
        "OK-ACCESS-SIGN": sign_request(secret, ts, "GET", path),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": passphrase,
    }
    status, text = await http.request("GET", BASE_URL + path, headers)
    try:
        res: Any = json.loads(text)
    except ValueError:
        raise OkxError(f"HTTP {status}: {text[:200]}") from None
    if str(res.get("code")) != "0":
        raise OkxError(f"HTTP {status} code {res.get('code')}: {res.get('msg') or text[:200]}")
    rows = [(Candle.from_row(r), str(r[7]) == "1" if len(r) > 7 else True) for r in res.get("data") or []]
    rows.sort(key=lambda x: x[0].ts)
    return rows


def feed(rec: Recorder, rows: list[tuple[Candle, bool]], last_ts: Optional[int]) -> Optional[int]:
    """確定した足のうち、まだ見ていないものを rec に流す。返り値は最後に流した足の ts"""
    if not rows:
        return last_ts
    if last_ts is not None and rows[0][0].ts > last_ts:
        # 取った範囲が前回と重なっていない = 間の足を取りこぼした。離れた終値からの差を 1 秒の動きと見ないように切る
        rec.prev_close = None
    for c, confirmed in rows:
        if confirmed and (last_ts is None or c.ts > last_ts):
            rec.push(c, True)
            last_ts = c.ts
    if rows[-1][0].ts != last_ts:
        # まだ確定していない一番新しい足は、値段の表示にだけ使う
        rec.last_price = rows[-1][0].c
    return last_ts


async def run(
    token: str, creds: list[str], rec: Recorder, status: Status, stop: asyncio.Event, http: Http, poll_sec: float = POLL_SEC
) -> None:
    limit = fetch_limit(poll_sec)
    last_ts: Optional[int] = None
    fails = 0
    _log(f"見る: {token} の 1 秒足を {poll_sec:g} 秒ごとに {limit} 本ずつ取る。{rec.threshold}% 以上を拾う")
    while not stop.is_set():
        wait = poll_sec
        try:
            rows = await fetch_candles(http, creds, token, limit, time.time())
            last_ts = feed(rec, rows, last_ts)
            if not status.connected:
                _log(f"取れた: 1 秒足 {len(rows)} 本")
            status.connected = True
            fails = 0
        except Exception as ex:  # noqa: BLE001  取れなくても落ちない。間を空けて取り直す
            status.connected = False
            status.reconnects += 1
            fails += 1
            wait = min(MAX_BACKOFF_SEC, poll_sec * 2 ** (fails - 1))
            _log(f"取れない ({type(ex).__name__}: {ex})。{wait:.0f} 秒後に取り直す")
        try:
            await asyncio.wait_for(stop.wait(), wait)
        except asyncio.TimeoutError:
            pass
