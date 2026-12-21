"""
公開データの取り方 (鍵不要)。

REST (直列。Binance fapi は 1 秒 1 回以下、Paradex は 0.4 秒以上あける。429 / 5xx は少し待って取り直す):
  Paradex  GET /v1/markets?asset_kind=PERP (刻み・最小注文額・price_bands_width・trading_mode)
           GET /v1/markets/summary?market=ALL (マーク価格。起動のときだけ。あとは WebSocket)
  Binance  GET /fapi/v1/exchangeInfo (数量の刻み)、GET /fapi/v1/premiumIndex (mark と資金調達。60 秒ごと)

WebSocket:
  Paradex  wss://ws.api.prod.paradex.trade/v1?sbeSchemaId=1&sbeSchemaVersion=3 (データは SBE バイナリ)。
           銘柄ごとに trades / order_book.{銘柄}.deltas (RPI なしの板の全体 + 差分) / funding_data / markets_summary。
           1 接続 200 購読まで、購読は順番に (0.15 秒あける)。板の連番が欠けたら、その銘柄の板を購読し直す (10 秒に 1 回まで)
  Binance  wss://fstream.binance.com/public/stream (bookTicker)、/market/stream (aggTrade)。各 1 接続
どれも切れたら 1 秒から倍々 (最大 60 秒) で待ってつなぎ直す。60 秒何も来なければ切ってつなぎ直す。
つなぎ直せない状態が 10 分続くか、受け取ったデータの処理 (戦略の側) で例外が出たら、FeedFatal でプロセスごと止める。
URL と購読の形は、調査リポジトリの pdx_gap_record.mjs で 2026-12-21 に確かめたもの。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

# 起動のときに import できなければすぐ分かるように、ここで読む (中で遅れて読むと、つないだときに初めて落ちる)
from websockets.asyncio.client import connect

from tbf.http import UrllibHttp, request_retrying
from tbf.pdxgap.sbe import SBE_QUERY, SbeError, decode_frame

PDX_REST = "https://api.prod.paradex.trade/v1/"
PDX_WS = "wss://ws.api.prod.paradex.trade/v1"
BN_REST = "https://fapi.binance.com/fapi/v1/"
BN_WS_BOOK = "wss://fstream.binance.com/public/stream?streams="
BN_WS_TRADE = "wss://fstream.binance.com/market/stream?streams="
SUBS_PER_CONN = 200
SUB_SPACING_SEC = 0.15
STALE_SEC = 60.0
RESUB_MIN_SEC = 10.0
FAIL_GIVEUP_SEC = 600.0   # つなぎ直せない状態がこれだけ続いたらプロセスを止める
BOOK_FEED = "deltas"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Pacer:
    """直列にして、前の呼び出しから gap 秒あける"""

    def __init__(self, gap: float) -> None:
        self.gap, self.last = gap, 0.0
        self.lock = asyncio.Lock()

    async def run(self, fn: Callable[[], Awaitable]):
        async with self.lock:
            w = self.last + self.gap - time.monotonic()
            if w > 0:
                await asyncio.sleep(w)
            try:
                return await fn()
            finally:
                self.last = time.monotonic()


class Rest:
    def __init__(self, http=None) -> None:
        self.http = http or UrllibHttp(timeout=20)
        self.pdx = Pacer(0.4)
        self.bn = Pacer(1.0)

    async def _get(self, pacer: Pacer, url: str):
        status, text = await pacer.run(lambda: request_retrying(self.http, "GET", url, {"accept": "application/json"}))
        if status != 200:
            raise RuntimeError(f"GET {url}: HTTP {status} {text[:200]}")
        return json.loads(text)

    async def pdx_markets(self) -> list[dict]:
        return (await self._get(self.pdx, PDX_REST + "markets?asset_kind=PERP"))["results"]

    async def pdx_summary(self) -> list[dict]:
        return (await self._get(self.pdx, PDX_REST + "markets/summary?market=ALL"))["results"]

    async def bn_exchange_info(self) -> list[dict]:
        return (await self._get(self.bn, BN_REST + "exchangeInfo"))["symbols"]

    async def bn_premium(self) -> list[dict]:
        return await self._get(self.bn, BN_REST + "premiumIndex")


@dataclass
class FeedStatus:
    name: str
    connected: bool = False
    last_msg: float = 0.0
    reconnects: int = 0
    decode_errors: int = 0
    messages: int = 0


class FeedFatal(Exception):
    """受信の処理 (戦略の側) で例外が出た、またはつなぎ直しが FAIL_GIVEUP_SEC 続けて失敗した。プロセスごと止める"""


def _call(fn, *a):
    """受け取ったデータを渡す関数の例外は、つなぎ直しで隠さずにプロセスを落とす"""
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        raise FeedFatal(f"受信の処理で例外: {type(e).__name__}: {e}") from e


class _Retry:
    """切れたら 1 秒から倍々 (最大 60 秒) で待つ。つながらない状態が FAIL_GIVEUP_SEC 続いたら FeedFatal"""

    def __init__(self, st: FeedStatus) -> None:
        self.st, self.backoff, self.fail_since = st, 1.0, None

    def ok(self) -> None:
        self.backoff, self.fail_since = 1.0, None

    async def failed(self, stop: asyncio.Event) -> None:
        if self.fail_since is None:
            self.fail_since = time.time()
        if time.time() - self.fail_since > FAIL_GIVEUP_SEC:
            raise FeedFatal(f"{self.st.name}: {FAIL_GIVEUP_SEC:g} 秒つなぎ直せない")
        self.st.reconnects += 1
        await _sleep_or_stop(stop, self.backoff)
        self.backoff = min(self.backoff * 2, 60.0)


class PdxConn:
    """Paradex の WebSocket 1 本。on_frame(解読済み, 受信時刻) が板の連番の欠けた銘柄を返したら購読し直す。
    on_down(約定のチャンネルの銘柄, 時刻) は切れたとき・つなぎ直す前、on_up(購読できた約定のチャンネルの銘柄, 時刻) は購読が終わったとき"""

    def __init__(
        self, name: str, channels: list[str], on_frame: Callable[[dict, int], str | None],
        on_open: Callable[[list[str]], None] = lambda ms: None,
        on_down: Callable[[list[str], int], None] = lambda ms, t: None,
        on_up: Callable[[list[str], int], None] = lambda ms, t: None,
    ) -> None:
        self.channels = channels
        self.on_frame, self.on_open, self.on_down, self.on_up = on_frame, on_open, on_down, on_up
        self.status = FeedStatus(name)
        self.ws = None
        self._rid = 0
        self._acks: dict[int, asyncio.Future] = {}
        self._last_resub: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()

    def markets(self) -> list[str]:
        """この接続で板を受けている銘柄 (つなぎ直したら、全体の板が来るまで使わない)"""
        return sorted({c.split(".")[1] for c in self.channels if c.startswith("order_book.")})

    def trade_markets(self, channels: list[str] | None = None) -> list[str]:
        return sorted({c.split(".")[1] for c in (self.channels if channels is None else channels) if c.startswith("trades.")})

    async def _subscribe(self, ch: str) -> bool:
        self._rid += 1
        rid = self._rid
        fut = asyncio.get_running_loop().create_future()
        self._acks[rid] = fut
        await self.ws.send(json.dumps({"jsonrpc": "2.0", "method": "subscribe", "params": {"channel": ch}, "id": rid}))
        try:
            resp = await asyncio.wait_for(fut, 3)
        except asyncio.TimeoutError:
            resp = None
        self._acks.pop(rid, None)
        await asyncio.sleep(SUB_SPACING_SEC)
        ok = bool(resp and resp.get("result") is not None and not resp.get("error"))
        if not ok:
            _log(f"{self.status.name}: 購読できなかった {ch}: {resp}")
        return ok

    async def _resub(self, market: str) -> None:
        t = time.monotonic()
        if t - self._last_resub.get(market, 0) < RESUB_MIN_SEC or self.ws is None:
            return
        self._last_resub[market] = t
        ch = f"order_book.{market}.{BOOK_FEED}"
        self._rid += 1
        try:
            await self.ws.send(json.dumps({"jsonrpc": "2.0", "method": "unsubscribe", "params": {"channel": ch}, "id": self._rid}))
            await asyncio.sleep(SUB_SPACING_SEC)
            await self._subscribe(ch)
        except Exception as e:  # noqa: BLE001  切れていれば、つなぎ直しで全部取り直す
            _log(f"{self.status.name}: {market} の板を購読し直せなかった: {type(e).__name__}: {e}")

    async def _reader(self) -> None:
        async for msg in self.ws:
            t = now_ms()
            self.status.last_msg = t / 1000
            self.status.messages += 1
            if isinstance(msg, str):
                try:
                    j = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                fut = self._acks.get(j.get("id")) if isinstance(j, dict) else None
                if fut is not None and not fut.done():
                    fut.set_result(j)
                continue
            try:
                d = decode_frame(msg)
            except SbeError:
                self.status.decode_errors += 1
                continue
            gap = _call(self.on_frame, d, t)
            if gap:
                task = asyncio.create_task(self._resub(gap))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def run(self, stop: asyncio.Event) -> None:
        retry = _Retry(self.status)
        while not stop.is_set():
            try:
                async with connect(f"{PDX_WS}?{SBE_QUERY}", max_size=2**24, open_timeout=20) as ws:
                    self.ws = ws
                    _call(self.on_open, self.markets())
                    reader = asyncio.create_task(self._reader())
                    acked = []
                    for ch in self.channels:
                        if reader.done() or stop.is_set():
                            break
                        if await self._subscribe(ch):
                            acked.append(ch)
                    _log(f"{self.status.name}: 購読 {len(acked)}/{len(self.channels)}")
                    self.status.connected = len(acked) == len(self.channels)
                    if not reader.done() and not stop.is_set():
                        retry.ok()
                        _call(self.on_up, self.trade_markets(acked), now_ms())
                    await _until(reader, stop, self.status)
            except FeedFatal:
                raise
            except Exception as e:  # noqa: BLE001
                if not stop.is_set():
                    _log(f"{self.status.name}: 切れた: {type(e).__name__}: {e}")
            self.ws = None
            self.status.connected = False
            _call(self.on_down, self.trade_markets(), now_ms())
            if stop.is_set():
                break
            await retry.failed(stop)


class BnConn:
    """Binance の WebSocket 1 本 (combined stream)。on_text(受信時刻, 文字列)"""

    def __init__(self, name: str, base: str, kind: str, symbols: list[str], on_text: Callable[[int, str], None]) -> None:
        self.base, self.kind, self.symbols, self.on_text = base, kind, symbols, on_text
        self.status = FeedStatus(name)

    def url(self) -> str:
        return self.base + "/".join(f"{s.lower()}@{self.kind}" for s in self.symbols)

    async def run(self, stop: asyncio.Event) -> None:
        retry = _Retry(self.status)
        while not stop.is_set():
            try:
                async with connect(self.url(), max_size=2**22, open_timeout=20) as ws:
                    retry.ok()
                    self.status.connected = True

                    async def read() -> None:
                        async for msg in ws:
                            t = now_ms()
                            self.status.last_msg = t / 1000
                            self.status.messages += 1
                            _call(self.on_text, t, msg if isinstance(msg, str) else msg.decode())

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


async def _until(reader: asyncio.Task, stop: asyncio.Event, st: FeedStatus) -> None:
    """読み手が終わる・止める合図・STALE_SEC 何も来ない、のどれかまで待つ"""
    try:
        while not reader.done() and not stop.is_set():
            await asyncio.wait({reader}, timeout=5)
            if st.last_msg and time.time() - st.last_msg > STALE_SEC:
                _log(f"{st.name}: {STALE_SEC:g} 秒何も来ないので、つなぎ直す")
                break
    finally:
        if not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        elif reader.exception() is not None and not stop.is_set():
            raise reader.exception()


async def _sleep_or_stop(stop: asyncio.Event, sec: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), sec)
    except asyncio.TimeoutError:
        pass


def bn_stream_symbol(raw: str) -> str | None:
    """combined stream の行から銘柄 (大文字) を、全部を読まずに取り出す: {"stream":"btcusdt@bookTicker","data":...}"""
    i = raw.find('"stream"')
    if i < 0:
        return None
    i = raw.find('"', raw.find(":", i + 8)) + 1
    j = raw.find("@", i)
    return raw[i:j].upper() if 0 < i < j else None


def pdx_channels(market: str) -> list[str]:
    return [f"trades.{market}", f"order_book.{market}.{BOOK_FEED}", f"funding_data.{market}", f"markets_summary.{market}"]


def split_channels(markets: list[str]) -> list[list[str]]:
    chans = [c for m in markets for c in pdx_channels(m)]
    return [chans[i : i + SUBS_PER_CONN] for i in range(0, len(chans), SUBS_PER_CONN)]
