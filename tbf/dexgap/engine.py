"""pdxgap の売買エンジンを、Paradex 以外の取引所の受信データで動かす。売買の決まりは pdxgap と同じ (docs/dexgap.md)"""

from __future__ import annotations

from tbf.dexgap.venues import Listing
from tbf.pdxgap.book import Book
from tbf.pdxgap.strategy import Engine

FUNDING_GAP_MS = 180_000   # 率を取った間隔がこれより空いたら、その間の資金調達は分からない


class TopBook(Book):
    """最良気配だけの板。指値より前に並んでいる量は見えないので、不明とする"""

    __slots__ = ()

    def ahead(self, buy: bool, price: float, same_price_only: bool = False) -> None:
        return None


class DexEngine(Engine):
    def __init__(self, venue, *a, **kw) -> None:
        self.maker_venue, self.maker_label, self.bot = venue.name, venue.label, venue.name + "gap"
        self._seq_top = 0
        self._rates: dict[str, tuple[int, float]] = {}   # 銘柄 -> (取った時刻, 1 時間に 1 枚が払う額 USD)
        super().__init__(*a, **kw)

    def set_markets(self, infos) -> None:
        super().set_markets(infos)
        for m in self.markets:
            self.md.books.setdefault(m, TopBook())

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
        self.broker.on_pdx_trade(m, created, "BUY" if buy else "SELL", px, qty, "FILL", f"{m}:{uid}")

    # ---- REST (60 秒ごと): マークと資金調達

    def on_listing(self, m: str, x: Listing, now: int) -> None:
        """資金調達は、前に取った率で時間に比例して積む (精算の時刻ちょうどには合わせない概算)"""
        self.md.marks[m], self.md.mark_times[m] = x.mark, now
        index = self.md.pdx_funding_index.get(m, 0.0)
        prev = self._rates.get(m)
        if prev is not None:
            if now - prev[0] <= FUNDING_GAP_MS:
                index += prev[1] * (now - prev[0]) / 3_600_000
            elif m in self.episodes:
                self.episodes[m].flag("maker_funding_gap")
        self._rates[m] = (now, x.funding_per_hour * x.mark)
        self.on_pdx_funding(m, index)

    def restore(self, data: dict) -> None:
        super().restore(data)
        # 積み上げの値はプロセスごとに 0 から始まる。前の値との差を資金調達と取り違えない
        for m, ep in self.episodes.items():
            ep.last_pidx = self.md.pdx_funding_index.get(m)
            ep.flag("maker_funding_gap")
