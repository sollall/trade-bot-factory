"""gap-paradex の売買エンジンを、Paradex 以外の取引所の受信データで動かす。売買の決まりは gap-paradex と同じ (docs/dexgap.md)"""

from __future__ import annotations

from tbf.dexgap.fast import FastPrices
from tbf.dexgap.usual import UsualGap
from tbf.dexgap.venues import Listing
from tbf.pdxgap.book import Book
from tbf.pdxgap.broker import BUY
from tbf.pdxgap.config import GRID, ON_LEAD
from tbf.pdxgap.strategy import ENTRY_BUY, ENTRY_SELL, EXIT, Engine

FUNDING_GAP_MS = 180_000   # 率を取った間隔がこれより空いたら、その間の資金調達は分からない


class TopBook(Book):
    """最良気配だけの板。指値より前に並んでいる量は見えないので、不明とする"""

    __slots__ = ()

    def ahead(self, buy: bool, price: float, same_price_only: bool = False) -> None:
        return None


class DexEngine(Engine):
    def __init__(self, venue, *a, **kw) -> None:
        self.maker_venue, self.maker_label, self.bot = venue.name, venue.label, "gap-" + venue.name
        self._seq_top = 0
        self._rates: dict[str, tuple[int, float]] = {}   # 銘柄 -> (取った時刻, 1 時間に 1 枚が払う額 USD)
        super().__init__(*a, **kw)
        self.fast = FastPrices()
        self.lead_status = None
        self.usual: UsualGap | None = None      # ふだんのずれ。None なら足さない
        # 置き直し方だけが違う仮想口座。受信データ (md・fast) は同じものを読み、注文・持ち高・損益は別々に持つ
        self.variant = ""
        self._lazy = False
        self.variant_of: DexEngine | None = None    # 比較用の口座なら本体
        self.mirrors: list[DexEngine] = []
        self.saved: dict = {}         # mirror の前回の状態

    @property
    def on_hedge_bbo(self):
        return self._on_bbo if self.cfg.requote != GRID else None

    # ---- 同じ受信データを、全部の口座に渡す。時計を全部進めてから md を変える (advance は受信の処理の最初に呼ばれる)

    def advance(self, now: int) -> None:
        super().advance(now)
        for x in self.mirrors:
            x.sched.advance(now)

    def start(self, now: int) -> None:
        super().start(now)
        for x in self.mirrors:
            x.start(now)

    def check_ratios(self) -> list[str]:
        for x in self.mirrors:
            x.check_ratios()
        return super().check_ratios()

    def on_trades_down(self, markets: list[str], t: int) -> None:
        super().on_trades_down(markets, t)
        for x in self.mirrors:
            x.on_trades_down(markets, t)

    def on_trades_up(self, markets: list[str], t: int) -> None:
        super().on_trades_up(markets, t)
        for x in self.mirrors:
            x.on_trades_up(markets, t)

    def on_pdx_funding(self, m: str, index: float) -> None:
        super().on_pdx_funding(m, index)
        for x in self.mirrors:
            x.on_pdx_funding(m, index)

    def on_bn_premium(self, rows: list[dict], now: int) -> None:
        super().on_bn_premium(rows, now)
        for x in self.mirrors:
            x.on_bn_premium(rows, now)

    # ---- 速い置き直し: 格子 (5 秒) を待たずに、危なくなった指値だけを逃がす

    def _on_bbo(self, m: str, now: int, bid: float, ask: float) -> None:
        self.advance(now)
        self.fast.set_bbo(m, now, (bid + ask) / 2)
        self._run_fast(m, now, lead_only=False)

    def on_hedge_book(self, sym: str, t: int, bids: list, asks: list) -> None:
        super().on_hedge_book(sym, t, bids, asks)
        if self.cfg.requote != GRID:
            self.fast.set_book(sym, t, (bids[0][0] + asks[0][0]) / 2)
            self._run_fast(sym, t, lead_only=False)

    def on_lead(self, m: str, now: int, mid: float) -> None:
        """Binance の仲値"""
        self.advance(now)
        self.fast.add_bn(m, now, mid)
        self._run_fast(m, now, lead_only=True)

    def _run_fast(self, m: str, now: int, lead_only: bool) -> None:
        for e in (self, *self.mirrors):
            if e.cfg.requote == ON_LEAD or (e.cfg.requote != GRID and not lead_only):
                e.escape(m, now)

    def _grid(self) -> None:
        """速い置き直しでは、格子でも requote_move 以上ずれた指値だけを動かす (取引所の注文回数の上限に当たらないため)"""
        if self.usual is not None and not self.variant_of:
            self._sample_usual(self.sched.now)
        self._lazy = self.cfg.requote != GRID
        super()._grid()
        self._lazy = False

    def _set(self, info, role: str, side: int, price: float, qty: float, post_only: bool, at: int) -> None:
        mark = self.md.marks.get(info.pdx)
        if mark and info.band is not None and abs(price / mark - 1) > info.band:
            self.counters.add("outside_band")      # 取引所の値幅制限の外。断られるので置かない
            self._cancel(info.pdx, role, at)
            return
        cur = self.placed.get((info.pdx, role))
        if self._lazy and cur and cur[0] == side and abs(price / cur[1] - 1) < self.cfg.requote_move and (role != EXIT or cur[2] == qty):
            return
        super()._set(info, role, side, price, qty, post_only, at)

    # ---- ふだんのずれ

    def _sample_usual(self, now: int) -> None:
        for m, info in self.markets.items():
            ref, book = self.md.ref_price(info, now, self.cfg.max_ref_age_sec * 1000), self.md.books.get(m)
            if not ref or book is None or not book.ok:
                continue
            bid, ask = book.best_bid(), book.best_ask()
            if bid and ask and ask / bid - 1 < self.cfg.gap_pct:      # 板が開きすぎているときの真ん中は当てにならない
                self.usual.add(m, now, (bid + ask) / 2 / ref - 1)
        self.usual.save(now)

    def usual_gap(self, m: str) -> float | None:
        """基準に足すずれ。使わない設定なら 0、まだ分からなければ None"""
        return 0.0 if self.usual is None else self.usual.get(m, self.sched.now)

    def _ref_factor(self, m: str) -> float:
        return 1 + (self.usual_gap(m) or 0.0)

    def tradable(self, m: str) -> str | None:
        why = super().tradable(m)
        if why is not None or self.usual is None:
            return why
        g = self.usual_gap(m)
        return "usual_unknown" if g is None else "usual_too_big" if abs(g) > self.cfg.usual_max else None

    def _place_exit(self, info, ep, ref: float | None, g: int) -> None:
        if self.usual_gap(info.pdx) is None:
            self.counters.add("exit_no_usual")     # ふだんのずれが分かるまで、閉じる値段を決められない
            return
        super()._place_exit(info, ep, ref, g)

    def _new_episode(self, f):
        ep = super()._new_episode(f)
        ep.usual_at_entry = self.usual_gap(f.market)
        return ep

    def _quote_refs(self, info, ref: float, g: int) -> tuple[float, float]:
        low, high = self._hedge_refs(info, ref, g)
        k = self._ref_factor(info.pdx)
        return low * k, high * k

    def _hedge_refs(self, info, ref: float, g: int) -> tuple[float, float]:
        """速い置き直しでは、Hyperliquid の最新の値段が基準。Binance が先に動いていれば、不利な側 (買いは下、売りは上) にだけ寄せる"""
        x = self.fast.hl.get(info.bn)
        if self.cfg.requote == GRID or x is None:
            return ref, ref
        now = x[1] * info.ratio
        ahead = now * self.fast.lead(info.bn, g) if self.cfg.requote == ON_LEAD else now
        return min(now, ahead), max(now, ahead)

    def escape(self, m: str, now: int) -> None:
        info = self.markets.get(m)
        ref = self.md.ref_price(info, now, self.cfg.max_ref_age_sec * 1000) if info else None
        if not ref or self.usual_gap(m) is None:
            return                    # 古い値段のときの扱いは格子に任せる
        low, high = self._quote_refs(info, ref, now)
        gap, move = self.cfg.gap_pct, self.cfg.requote_move
        ep = self.episodes.get(m)
        buy, sell = self.placed.get((m, ENTRY_BUY)), self.placed.get((m, ENTRY_SELL))
        for role, bad in ((ENTRY_BUY, buy and buy[1] > low * (1 - gap + move)), (ENTRY_SELL, sell and sell[1] < high * (1 + gap - move))):
            if not bad:
                continue
            self.counters.add("escape_entry")
            if ep is not None:
                self._cancel(m, role, now)
            else:
                self._place_entries(info, ref, now, (role,))
        out = self.placed.get((m, EXIT))
        if ep is not None and out is not None and (out[1] > low * (1 + move) if out[0] == BUY else out[1] < high * (1 - move)):
            self.counters.add("escape_exit")
            self._place_exit(info, ep, ref, now)

    def set_markets(self, infos) -> None:
        super().set_markets(infos)
        for m in self.markets:
            self.md.books.setdefault(m, TopBook())
        for x in self.mirrors:
            x.set_markets(infos)

    # ---- WebSocket

    def on_top(self, m: str, now: int, top: tuple | None) -> None:
        """最良気配 (買い値, 量, 売り値, 量)。None か、買いと売りが逆転していれば、次に届くまで板を使わない"""
        self.advance(now)
        book = self.md.book(m)
        if top is None or not 0 < top[0] < top[2]:
            book.invalidate()
            return
        self._seq_top += 1
        book.snapshot([top[:2]], [top[2:]], self._seq_top, now)

    def on_venue_trade(self, m: str, now: int, created: int, buy: bool, px: float, qty: float, uid: str) -> None:
        self.advance(now)
        self.counters.add("pdx_trades")
        info = self.markets.get(m)
        if info is None:
            return
        self.last_trade[m] = (created, px)
        self._sample_gap(m, now, self.md.ref_price(info, now, self.cfg.max_ref_age_sec * 1000), trade_only=True)
        for e in (self, *self.mirrors):
            e.broker.on_pdx_trade(m, created, "BUY" if buy else "SELL", px, qty, "FILL", f"{m}:{uid}")

    # ---- REST (60 秒ごと): マークと資金調達

    def on_listing(self, m: str, x: Listing, now: int) -> None:
        """資金調達は、前に取った率で時間に比例して積む (精算の時刻ちょうどには合わせない概算)"""
        self.md.marks[m], self.md.mark_times[m] = x.mark, now
        index = self.md.pdx_funding_index.get(m, 0.0)
        prev = self._rates.get(m)
        if prev is not None:
            if now - prev[0] <= FUNDING_GAP_MS:
                index += prev[1] * (now - prev[0]) / 3_600_000
            else:
                for e in (self, *self.mirrors):
                    if m in e.episodes:
                        e.episodes[m].flag("maker_funding_gap")
        self._rates[m] = (now, x.funding_per_hour * x.mark)
        self.on_pdx_funding(m, index)

    def restore(self, data: dict) -> None:
        super().restore(data)
        # 積み上げの値はプロセスごとに 0 から始まる。前の値との差を資金調達と取り違えない
        for m, ep in self.episodes.items():
            ep.last_pidx = self.md.pdx_funding_index.get(m)
            ep.flag("maker_funding_gap")
        for x in self.mirrors:
            x.restore(x.saved)
