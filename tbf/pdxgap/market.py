"""銘柄の対応 (Paradex の perp ↔ Binance の USDT perp) と、両取引所の最新の値段の置き場。どちらも paper と live で共通"""

from __future__ import annotations

import heapq
from collections import deque
import json
import math
from dataclasses import dataclass, field
from typing import Callable

from tbf.pdxgap.book import Book

BUY, SELL = 1, -1


def side_name(side: int) -> str:
    return "buy" if side == BUY else "sell"


@dataclass(frozen=True)
class MarketInfo:
    pdx: str               # Paradex の名前 (BTC-USD-PERP)
    bn: str                # Binance の名前 (BTCUSDT)
    # Paradex の 1 枚 = Binance の ratio 枚。値段は Paradex = Binance × ratio (kPEPE ↔ 1000PEPEUSDT なら 1、kPEPE ↔ PEPEUSDT なら 1000)
    ratio: float
    tick: float            # Paradex の値段の刻み
    size_step: float       # Paradex の数量の刻み
    min_notional: float    # Paradex の最小注文額 (USD)
    bn_step: float         # Binance の成行の数量の刻み
    band: float | None = None          # Paradex の price_bands_width (マーク価格からの値幅制限)
    trading_mode: str = "STANDARD"
    hedge_fee: float | None = None     # この銘柄だけのヘッジの手数料。None なら設定の値


def map_universe(pdx_markets: list[dict], bn_symbols: list[dict], only: tuple[str, ...] = ()) -> tuple[list[MarketInfo], list[str]]:
    """Paradex の perp のうち、Binance の USDT perp に名前が対応するもの。戻り値: (対応した銘柄, 対応が無い Paradex の名前)
    名前の付け方は調査リポジトリの pdx_gap_record.mjs と同じ (Paradex の k 付き = 1000 倍、Binance の 1000 / 1000000 / 1M 付き)"""
    bn: dict[str, dict] = {}
    for x in bn_symbols:
        if x.get("quoteAsset") == "USDT" and x.get("contractType") in ("PERPETUAL", "TRADIFI_PERPETUAL") and x.get("status", "TRADING") == "TRADING":
            bn[x["baseAsset"]] = x
    out, miss = [], []
    for x in pdx_perps(pdx_markets, only):
        core, pdx_mult = pdx_core(x["base_currency"])
        hit, bn_mult = None, 1
        for pre, mult in (("", 1), ("1000", 1000), ("1000000", 1_000_000), ("1M", 1_000_000)):
            if pre + core in bn:
                hit, bn_mult = bn[pre + core], mult
                break
        if hit is None:
            miss.append(x["symbol"])
            continue
        out.append(pdx_market_info(x, hit["symbol"], pdx_mult / bn_mult, _bn_step(hit)))
    return out, miss


def pdx_perps(pdx_markets: list[dict], only: tuple[str, ...]) -> list[dict]:
    return [
        x for x in pdx_markets
        if x.get("symbol", "").endswith("-PERP") and x.get("asset_kind", "PERP") == "PERP" and (not only or x["symbol"] in only)
    ]


def pdx_core(base: str) -> tuple[str, int]:
    """Paradex の基軸の名前を (元の名前, 1 枚あたりの倍率) に分ける: kPEPE → (PEPE, 1000)"""
    return (base[1:], 1000) if len(base) > 1 and base[0] == "k" and base[1].isupper() else (base, 1)


def pdx_market_info(x: dict, hedge_symbol: str, ratio: float, hedge_step: float) -> MarketInfo:
    return MarketInfo(
        pdx=x["symbol"], bn=hedge_symbol, ratio=ratio,
        tick=float(x["price_tick_size"]), size_step=float(x["order_size_increment"]),
        min_notional=float(x.get("min_notional") or 0), bn_step=hedge_step,
        band=float(x["price_bands_width"]) if x.get("price_bands_width") not in (None, "") else None,
        trading_mode=str(x.get("trading_mode") or "STANDARD"),
    )


def _bn_step(sym: dict) -> float:
    steps = {f["filterType"]: float(f.get("stepSize") or 0) for f in sym.get("filters", []) if "stepSize" in f}
    return steps.get("MARKET_LOT_SIZE") or steps.get("LOT_SIZE") or 1e-8


@dataclass
class Quote:
    bid: float
    bid_qty: float
    ask: float
    ask_qty: float
    t: int       # 受け取った時刻 (ms)
    version: int  # 気配が変わるたびに増える (同じ気配の表示数量を二度使わないため)
    levels: tuple | None = None   # (買い, 売り) の板。あればヘッジは板を順に食う (Hyperliquid)


QUOTE_HISTORY_MS = 10_000   # Binance の気配を予定時刻の値で読むため、これだけ前まで残す
TRADE_HISTORY_MS = 30_000   # Binance の約定 (表示超えのヘッジの評価用)


class MarketData:
    """両取引所の最新の値段。WebSocket から入れる。値段は各取引所の単位のまま (換算は MarketInfo.ratio)。
    Binance の気配と約定は少し前まで残し、「予定時刻より前に受け取った値」で読めるようにする (ループの遅れで先の情報を使わない)"""

    def __init__(self) -> None:
        self.books: dict[str, Book] = {}
        self.marks: dict[str, float] = {}
        self.mark_times: dict[str, int] = {}  # Paradex マークの受信時刻 (ms)
        self.pdx_funding_index: dict[str, float] = {}
        # Paradex の約定のチャンネルを受けているか (購読が終わってから True。切れたら False = 欠損中)
        self.trades_ok: dict[str, bool] = {}
        self.bn_last: dict[str, tuple[int, float]] = {}       # Binance の最後の約定 (受け取った時刻, 値段)
        self.bn_trades: dict[str, deque] = {}                 # Binance の約定 (約定時刻 T, 値段)
        # bookTicker: (受け取った時刻, 版, 行そのまま or Quote)。行は多いので使うときだけ読む
        self._bn_quotes: dict[str, deque] = {}
        self._bn_qver: dict[str, int] = {}
        self.bn_premium: dict[str, dict] = {}                  # premiumIndex の行 (mark・資金調達)。_polled = 取った時刻
        self.bn_funding_interval: dict[str, int] = {}          # 見えた精算の間隔 (ms)。止まっていた間の回数を数えるのに使う

    def book(self, m: str) -> Book:
        b = self.books.get(m)
        if b is None:
            b = self.books[m] = Book()
        return b

    def _push_quote(self, sym: str, t: int, item) -> None:
        v = self._bn_qver[sym] = self._bn_qver.get(sym, 0) + 1
        dq = self._bn_quotes.get(sym)
        if dq is None:
            dq = self._bn_quotes[sym] = deque()
        dq.append([t, v, item])
        while len(dq) > 1 and dq[1][0] < t - QUOTE_HISTORY_MS:
            dq.popleft()

    def set_bn_quote_raw(self, sym: str, t: int, raw: str) -> None:
        self._push_quote(sym, t, raw)

    def set_bn_quote(self, sym: str, t: int, bid: float, bid_qty: float, ask: float, ask_qty: float) -> None:
        self._push_quote(sym, t, (bid, bid_qty, ask, ask_qty))

    def set_hedge_book(self, sym: str, t: int, bids: list, asks: list) -> None:
        """Hyperliquid の板 (片側数段)。基準の値段は仲値"""
        (bid, bq), (ask, aq) = bids[0], asks[0]
        v = self._bn_qver.get(sym, 0) + 1
        self._push_quote(sym, t, Quote(bid, bq, ask, aq, t, v, (bids, asks)))
        self.bn_last[sym] = (t, (bid + ask) / 2)

    @staticmethod
    def _quote(e: list) -> "Quote":
        t, v, item = e
        if isinstance(item, Quote):
            return item
        if isinstance(item, str):
            d = json.loads(item)
            d = d.get("data", d)
            item = (float(d["b"]), float(d["B"]), float(d["a"]), float(d["A"]))
        q = Quote(item[0], item[1], item[2], item[3], t, v)
        e[2] = q
        return q

    def bn_quote(self, sym: str) -> "Quote | None":
        dq = self._bn_quotes.get(sym)
        return self._quote(dq[-1]) if dq else None

    def bn_quote_at(self, sym: str, t: int) -> "Quote | None":
        """t までに受け取った最後の気配"""
        dq = self._bn_quotes.get(sym)
        if not dq:
            return None
        for e in reversed(dq):
            if e[0] <= t:
                return self._quote(e)
        return None

    def clear_bn_quotes(self, sym: str) -> None:
        self._bn_quotes.pop(sym, None)

    def add_bn_trade(self, sym: str, t_recv: int, t_trade: int, px: float) -> None:
        self.bn_last[sym] = (t_recv, px)
        dq = self.bn_trades.get(sym)
        if dq is None:
            dq = self.bn_trades[sym] = deque()
        dq.append((t_trade, px))
        while dq and dq[0][0] < t_trade - TRADE_HISTORY_MS:
            dq.popleft()

    def bn_trades_between(self, sym: str, a: int, b: int) -> list[float]:
        """約定時刻が (a, b] の Binance の約定の値段"""
        return [p for T, p in self.bn_trades.get(sym, ()) if a < T <= b]

    def ref_price(self, info: MarketInfo, now: int, max_age_ms: float) -> float | None:
        """入口と出口の基準: Binance の最後の約定値を Paradex の単位にしたもの。古ければ None"""
        x = self.bn_last.get(info.bn)
        if x is None or now - x[0] > max_age_ms:
            return None
        return x[1] * info.ratio

    def pdx_mark_ratio(self, info: MarketInfo) -> float | None:
        """Paradex のマーク ÷ (Binance のマーク × ratio)。両方そろっていなければ None"""
        a = self.marks.get(info.pdx)
        p = self.bn_premium.get(info.bn)
        if not a or not p:
            return None
        b = float(p.get("markPrice") or 0) * info.ratio
        return a / b if b > 0 else None


class Scheduler:
    """時刻つきの用事の列。paper の遅れ (置き直し 500ms・ヘッジ 1 秒) と 5 秒ごとの置き直しを、同じ時計で順に動かす。
    時計は外から進める (run は実際の時刻、テストは人工の時刻)"""

    def __init__(self, now: int = 0) -> None:
        self.now = now
        self._heap: list = []
        self._seq = 0

    def at(self, t: int, fn: Callable, *a) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (t, self._seq, fn, a))

    def next_time(self) -> float:
        return self._heap[0][0] if self._heap else math.inf

    def advance(self, t: int) -> None:
        while self._heap and self._heap[0][0] <= t:
            tt, _, fn, a = heapq.heappop(self._heap)
            self.now = max(self.now, tt)
            fn(*a)
        self.now = max(self.now, t)


@dataclass
class Counters:
    """数えるだけのもの (Grafana と report 用)"""

    c: dict[str, int] = field(default_factory=dict)

    def add(self, k: str, n: int = 1) -> None:
        self.c[k] = self.c.get(k, 0) + n

    def get(self, k: str) -> int:
        return self.c.get(k, 0)
