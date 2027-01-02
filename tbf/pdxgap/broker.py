"""
注文の出し先 (Broker)。戦略 (tbf/pdxgap/strategy.py) はここだけを呼ぶので、paper と live で同じ戦略のコードが動く。

  set_order(銘柄, 役目, 向き, 値段, 数量, post_only, at)   指値を置く・置き直す (同じ値段なら指値はそのままで数量だけ直す)
  cancel(銘柄, 役目, at)                                  指値を取り消す
  hedge(銘柄, 向き, 数量, at)                              Binance で成行 (ヘッジ・ヘッジを解く)
  take(銘柄, 向き, 数量, at)                               Paradex で板を食う (max_hold を超えて after_max_hold = "market" のときだけ)
at は「出すと決めた時刻」(ms)。約定に反応するときは、その約定の取引所の時刻 (createdAt) を渡す。

結果は bind() で渡された関数に返す: on_fill (Paradex の約定)、on_hedge (Binance の約定)、on_reject (post-only で断られた等)。
entry_room() は新規 (入口) に使ってよい残りの額 (USD)。超える分の入口の約定は作らない (max_open_usd)。
役目は "entry_buy" / "entry_sell" / "exit"。

PaperBroker は、公開データ (Paradex の約定と RPI なしの板、Binance の最良気配と約定) から約定を作る。
決めごとは合意仕様の再生 (調査リポジトリの pdx_gap_replay.py) に合わせた:
- 指値が効くのは at + order_latency_ms から。取り消しも同じだけ遅れて効く (その間の約定は入る)。時刻は取引所の約定時刻で比べる。
- 同じ値段への置き直しは、指値をそのまま (数量だけ直す)。値段が変われば置き直し。
- 取得: Paradex の通常約定 (FILL。RPI・清算・ブロックなどは除く) のうち、正しい向き (自分が買いなら相手は売り) で
  自分の値段を厳密に通過した (同値は除く) ものの数量 × 取得割合 (入口 entry_fill_fraction・出口 exit_fill_fraction)。
  数量の刻みで切り下げ、指値の残りまで。部分約定あり。
- 先客 (指値が効いた時点の RPI なしの板で、同じ側の同値・より良い値段の量。ahead_scope = "same_price" なら同値だけ) は
  記録するだけで、取得の量からは引かない。
- 欠損中は新規の約定を作らない: その銘柄の約定のチャンネルが切れている (つなぎ直しの購読が終わるまで) か、板が欠けている間の約定は数えない。
- post_only の指値は、効く時点の板で即約定する値段なら置かずに断る (on_reject)。板が無ければ置く。
- ヘッジは at + hedge_latency_ms の時点までに受け取った Binance の反対側の最良気配。表示数量 (同じ気配で先に使った分を引く) まではその値段、
  超えた分はその後 1 秒間の Binance の約定の最悪値で評価して印 (over)。その間に約定が無ければ値段不明の印 (unknown。
  記録のため最良気配の値段で数え、戦略はその取得を損益の通算から外す)。気配が無いか 5 秒より古ければ失敗 (戦略が取り直す)。
- hedge = "hyperliquid" のヘッジは、上の代わりに、その時点の板 (片側 5 段) を順に食う。足りない分は失敗として 1 秒後に取り直す。
- take は at + order_latency_ms の RPI なしの板を、マーク価格 ± price_bands_width の内側だけ食う (taker)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from tbf.pdxgap.book import floor_to
from tbf.pdxgap.config import LIVE, SAME_PRICE, Config
from tbf.pdxgap.market import BUY, SELL, Counters, MarketData, MarketInfo, Quote, Scheduler

QUOTE_MAX_AGE_MS = 5000
CLOSED_KEEP_MS = 60_000     # 取り消したあとも、遅れて届く約定のために指値を覚えておく時間
HL_MIN_USD = 10.0           # Hyperliquid の最小の注文額
OVER_WINDOW_MS = 1000       # 表示超えの分を評価する Binance の約定の窓
OVER_SETTLE_MS = 3000       # その窓の約定が届くのを待つ時間


@dataclass
class Fill:
    """Paradex の約定 (自分の分)"""

    market: str
    role: str          # entry_buy / entry_sell / exit / take
    side: int          # BUY / SELL
    qty: float
    px: float
    fee_rate: float
    t: int             # 約定の時刻 (取引所の createdAt、ms)
    order_id: str = ""
    trade_id: str = ""
    ahead: float | None = None   # 指値が効いた時点の先客の量 (記録だけ)
    late: bool = False           # 指値が取り消し・約定で閉じたあとに届いた約定 (約定の時刻は効いていた間)


@dataclass
class HedgeFill:
    """Binance の成行の結果。ok が False なら約定していない (戦略が取り直す)"""

    market: str
    side: int
    qty: float
    px: float
    fee_rate: float
    t: int
    ok: bool = True
    over: bool = False        # 最良気配の表示数量を超えた分 (その後 1 秒の約定の最悪値で評価)
    unknown: bool = False     # 表示超えで、評価する約定も無かった (値段不明)
    reason: str = ""


class Broker(Protocol):
    name: str
    counters: Counters

    def bind(self, on_fill: Callable[[Fill], None], on_hedge: Callable[[HedgeFill], None],
             on_reject: Callable[[str, str, str], None], entry_room: Callable[[], float]) -> None: ...

    def set_order(self, info: MarketInfo, role: str, side: int, price: float, qty: float, post_only: bool, at: int) -> None: ...

    def cancel(self, market: str, role: str, at: int) -> None: ...

    def hedge(self, info: MarketInfo, side: int, qty: float, at: int) -> None: ...

    def take(self, info: MarketInfo, side: int, qty: float, at: int) -> None: ...

    def on_pdx_trade(self, market: str, created: int, side: str, px: float, sz: float, ttype: str, trade_id: str | None) -> None: ...

    def open_orders(self) -> list[dict]: ...


@dataclass
class PaperOrder:
    id: str
    market: str
    role: str
    side: int
    price: float
    qty: float                 # 残り
    size_step: float
    active_from: int
    ahead: float | None        # 効いた時点の先客 (記録だけ)。None = 板が無くて測れない
    active_until: int | None = None
    filled: float = 0.0


@dataclass
class PaperBroker:
    """公開データから約定を作る。注文はどこにも出さない"""

    cfg: Config
    md: MarketData
    sched: Scheduler
    name: str = "paper"
    counters: Counters = field(default_factory=Counters)

    def __post_init__(self) -> None:
        self.orders: dict[tuple[str, str], PaperOrder] = {}
        self.closed: list[PaperOrder] = []
        self._seen: dict[str, int] = {}
        self._used: dict[tuple[str, int], tuple[int, float]] = {}   # (Binance の銘柄, 向き) -> (気配の版, 使った表示数量)
        self._n = 0
        self._on_fill: Callable[[Fill], None] = lambda f: None
        self._on_hedge: Callable[[HedgeFill], None] = lambda h: None
        self._on_reject: Callable[[str, str, str], None] = lambda m, r, why: None
        self._entry_room: Callable[[], float] = lambda: float("inf")

    def bind(self, on_fill, on_hedge, on_reject, entry_room=None) -> None:
        self._on_fill, self._on_hedge, self._on_reject = on_fill, on_hedge, on_reject
        if entry_room is not None:
            self._entry_room = entry_room

    @property
    def _lat(self) -> int:
        return self.cfg.paper.order_latency_ms

    # ---- 指値

    def set_order(self, info: MarketInfo, role: str, side: int, price: float, qty: float, post_only: bool, at: int) -> None:
        self.sched.at(at + self._lat, self._apply_set, at + self._lat, info, role, side, price, qty, post_only)

    def cancel(self, market: str, role: str, at: int) -> None:
        self.sched.at(at + self._lat, self._apply_cancel, at + self._lat, market, role)

    def _close(self, o: PaperOrder, t: int) -> None:
        o.active_until = t
        self.orders.pop((o.market, o.role), None)
        self.closed.append(o)

    def _apply_cancel(self, t: int, market: str, role: str) -> None:
        o = self.orders.get((market, role))
        if o is not None:
            self._close(o, t)

    def _apply_set(self, t: int, info: MarketInfo, role: str, side: int, price: float, qty: float, post_only: bool) -> None:
        key = (info.pdx, role)
        cur = self.orders.get(key)
        if cur is not None and cur.side == side and abs(cur.price - price) <= info.tick * 1e-6:
            cur.qty = qty  # 同じ値段: 指値はそのまま、数量だけ直す
            if cur.qty <= 0:
                self._close(cur, t)
            return
        if cur is not None:
            self._close(cur, t)
        if qty <= 0:
            return
        book = self.md.book(info.pdx)
        if post_only:
            if book.ok:
                opp = book.best_bid() if side == SELL else book.best_ask()
                if opp is not None and ((side == SELL and opp >= price) or (side == BUY and opp <= price)):
                    self.counters.add("post_only_rejects")
                    self._on_reject(info.pdx, role, "post_only")
                    return
            else:
                self.counters.add("post_only_unchecked")
        ahead = book.ahead(side == BUY, price, self.cfg.ahead_scope == SAME_PRICE) if book.ok else None
        if ahead is None:
            self.counters.add("orders_ahead_unknown")
        self._n += 1
        self.orders[key] = PaperOrder(f"p{self._n}", info.pdx, role, side, price, qty, info.size_step, t, ahead)
        self.counters.add("orders_placed")

    def open_orders(self) -> list[dict]:
        return [
            {"market": o.market, "role": o.role, "side": o.side, "price": o.price, "qty": o.qty, "ahead": o.ahead, "since": o.active_from}
            for o in self.orders.values()
        ]

    # ---- 約定の判定

    def on_pdx_trade(self, market: str, created: int, side: str, px: float, sz: float, ttype: str, trade_id: str | None) -> None:
        if trade_id:
            if trade_id in self._seen:
                self.counters.add("dup_trades")
                return
            self._seen[trade_id] = created
            if len(self._seen) > 200_000:
                cut = created - 3_600_000
                self._seen = {k: v for k, v in self._seen.items() if v >= cut}
        now = self.sched.now
        self.closed = [o for o in self.closed if now - (o.active_until or now) <= CLOSED_KEEP_MS]
        cands = [o for o in self.orders.values() if o.market == market] + [o for o in self.closed if o.market == market]
        for o in cands:
            if not (o.active_from <= created < (o.active_until if o.active_until is not None else float("inf"))):
                continue
            # 自分が買いなら、売りの約定が自分の値段より厳密に下で起きたとき (同値は数えない)
            through = (o.side == BUY and side == "SELL" and px < o.price) or (o.side == SELL and side == "BUY" and px > o.price)
            if not through:
                continue
            if ttype != "FILL":
                self.counters.add(f"through_not_fill_{ttype.lower()}")
                continue
            if not self.md.trades_ok.get(market, False) or not self.md.book(market).ok:
                self.counters.add("through_in_gap")
                continue
            entry = o.role.startswith("entry")
            q = min(sz * (self.cfg.entry_fill_fraction if entry else self.cfg.exit_fill_fraction), o.qty)
            if entry:
                room = self._entry_room()
                val = self.md.marks.get(market) or o.price   # 戦略の open_usd と同じ値段 (マーク) で額を数える
                if room < q * val:
                    self.counters.add("through_over_max_open")
                    q = max(0.0, room / val)
            q = floor_to(q, o.size_step)
            if q <= 0:
                continue
            o.qty = round(o.qty - q, 12)
            o.filled += q
            late = o.active_until is not None and now >= o.active_until
            self.counters.add("fills")
            if late:
                self.counters.add("late_fills")
            self._on_fill(Fill(o.market, o.role, o.side, q, o.price, self.cfg.fees.pdx_maker, created, o.id, trade_id or "", o.ahead, late))
            if o.qty < o.size_step / 2 and o.active_until is None:
                self._close(o, created)

    # ---- Paradex で板を食う

    def take(self, info: MarketInfo, side: int, qty: float, at: int) -> None:
        self.sched.at(at + self._lat, self._apply_take, at + self._lat, info, side, qty)

    def _apply_take(self, t: int, info: MarketInfo, side: int, qty: float) -> None:
        book = self.md.book(info.pdx)
        if not book.ok:
            self.counters.add("take_no_book")
            return
        mark = self.md.marks.get(info.pdx)
        lim = None
        if mark is not None and info.band is not None:
            lim = mark * (1 - info.band) if side == SELL else mark * (1 + info.band)
        got, avg, bottom = book.sweep(side == SELL, qty, lim)
        got = floor_to(got, info.size_step)
        if bottom:
            self.counters.add("take_book_bottom")
        if got <= 0 or avg is None:
            self.counters.add("take_nothing")
            return
        self.counters.add("takes")
        self._on_fill(Fill(info.pdx, "take", side, got, avg, self.cfg.fees.pdx_taker, t))

    # ---- Binance

    def hedge(self, info: MarketInfo, side: int, qty: float, at: int) -> None:
        T = at + self.cfg.paper.hedge_latency_ms
        self.sched.at(T, self._apply_hedge, T, info, side, qty)

    def _hedge_fee(self, info: MarketInfo) -> float:
        return self.cfg.hedge_taker if info.hedge_fee is None else info.hedge_fee

    def _apply_hedge(self, T: int, info: MarketInfo, side: int, qty: float) -> None:
        q = self.md.bn_quote_at(info.bn, T)
        if q is None or T - q.t > QUOTE_MAX_AGE_MS:
            self.counters.add("hedge_no_quote")
            self._on_hedge(HedgeFill(info.pdx, side, qty, 0.0, 0.0, T, ok=False, reason="no_quote"))
            return
        if q.levels is not None:
            self._hedge_book(T, info, side, qty, q)
            return
        px, disp = (q.ask, q.ask_qty) if side == BUY else (q.bid, q.bid_qty)
        ver, used = self._used.get((info.bn, side), (-1, 0.0))
        if ver != q.version:
            used = 0.0
        take = min(qty, max(0.0, disp - used))
        over = round(qty - take, 12)
        self._used[(info.bn, side)] = (q.version, used + qty)
        self.counters.add("hedges")
        if take > 0:
            self._on_hedge(HedgeFill(info.pdx, side, take, px, self._hedge_fee(info), T))
        if over > 0:
            self.counters.add("hedge_over_display")
            self.sched.at(T + OVER_WINDOW_MS + OVER_SETTLE_MS, self._hedge_over, T, info, side, over, px)

    def _hedge_book(self, T: int, info: MarketInfo, side: int, qty: float, q: Quote) -> None:
        """見えている板を良い値段から順に食う (Hyperliquid)。同じ板で先に使った分は飛ばす。足りない分は失敗として返し、戦略が取り直す"""
        ver, used = self._used.get((info.bn, side), (-1, 0.0))
        skip, left, usd = (used if ver == q.version else 0.0), qty, 0.0
        start = skip
        for px, sz in q.levels[1 if side == BUY else 0]:
            free = max(0.0, sz - skip)
            skip = max(0.0, skip - sz)
            take = min(left, free)
            left -= take
            usd += take * px
            if left <= info.bn_step * 1e-6:
                left = 0.0
                break
        got = floor_to(qty - left, info.bn_step)
        if got > 0:
            px = usd / (qty - left)
            self._used[(info.bn, side)] = (q.version, start + got)
            self.counters.add("hedges")
            if got * px < HL_MIN_USD:
                self.counters.add("hedge_below_min")   # 本物では断られる小ささ。数えるだけ
            self._on_hedge(HedgeFill(info.pdx, side, got, px, self._hedge_fee(info), T))
        rest = round(qty - got, 12)
        if rest >= info.bn_step / 2:
            self.counters.add("hedge_book_short")
            self._on_hedge(HedgeFill(info.pdx, side, rest, 0.0, 0.0, T, ok=False, reason="book_short"))

    def _hedge_over(self, T: int, info: MarketInfo, side: int, qty: float, quote_px: float) -> None:
        w = self.md.bn_trades_between(info.bn, T, T + OVER_WINDOW_MS)
        if w:
            px = max(w) if side == BUY else min(w)
            self._on_hedge(HedgeFill(info.pdx, side, qty, px, self._hedge_fee(info), T, over=True))
        else:
            self.counters.add("hedge_over_unknown")
            self._on_hedge(HedgeFill(info.pdx, side, qty, quote_px, self._hedge_fee(info), T, over=True, unknown=True))


class LiveBroker:
    """本物の注文を出す側。まだ作っていない (docs/pdxgap.md の「live にするには」)。
    作るときは PaperBroker と同じメソッドを持たせ、on_fill は Paradex の非公開の fills チャンネル、on_hedge は Binance の
    注文の応答から呼ぶ。二重発注を避けるため、Paradex は client_id、Binance は newClientOrderId を注文ごとに決めて、送る前に状態に残す"""

    name = "live"

    def __init__(self, *_a, **_k) -> None:
        raise NotImplementedError(LIVE_NOT_READY)


LIVE_NOT_READY = 'mode = "live" はまだ作っていない (Paradex の注文の署名・Hyperliquid の注文・鍵の置き場所が未実装)。docs/pdxgap.md の「live にするには」'


def check_mode(cfg: Config) -> None:
    """起動してよい mode か (通信しない。config のチェックでも呼ぶ)"""
    if cfg.mode == LIVE:
        raise ValueError(LIVE_NOT_READY)


def make_broker(cfg: Config, md: MarketData, sched: Scheduler) -> Broker:
    check_mode(cfg)
    return PaperBroker(cfg, md, sched)
