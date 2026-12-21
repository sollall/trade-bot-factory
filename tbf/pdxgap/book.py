"""Paradex の RPI なしの板 (WebSocket の order_book.{銘柄}.deltas)。最初に板の全体、あとは差分が連番つきで来る"""

from __future__ import annotations

import math


class Book:
    """価格 → 数量。差分は「前の連番 + 1」でなければ欠けとみなし、次の全体の板 (snapshot) まで使わない (ok = False)"""

    __slots__ = ("bids", "asks", "seq", "ok", "gaps", "t")

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.seq: int | None = None
        self.ok = False
        self.gaps = 0
        self.t: int | None = None

    def snapshot(self, bids, asks, seq: int, t: int | None = None) -> None:
        self.bids = {p: s for p, s in bids if s > 0}
        self.asks = {p: s for p, s in asks if s > 0}
        self.seq, self.ok, self.t = seq, True, t

    def delta(self, bids, asks, seq: int, t: int | None = None) -> bool:
        """差分を当てる。欠けていたら False (呼び出し側は購読し直して全体の板を取り直す)"""
        if not self.ok or self.seq is None or seq != self.seq + 1:
            if self.ok:
                self.gaps += 1
            self.ok = False
            return False
        for side, lv in ((self.bids, bids), (self.asks, asks)):
            for p, s in lv:
                if s == 0:
                    side.pop(p, None)
                else:
                    side[p] = s
        self.seq, self.t = seq, t
        return True

    def invalidate(self) -> None:
        self.ok = False

    def best_bid(self) -> float | None:
        return max(self.bids) if self.bids else None

    def best_ask(self) -> float | None:
        return min(self.asks) if self.asks else None

    def ahead(self, buy: bool, price: float, same_price_only: bool = False) -> float:
        """自分の指値 (buy なら買いの price) より前に並んでいる量: 同じ側で、同値かより良い値段の段の合計。
        same_price_only なら同値の段だけ"""
        side = self.bids if buy else self.asks
        if same_price_only:
            return sum(s for p, s in side.items() if abs(p - price) <= 1e-12 * max(1.0, abs(price)))
        if buy:
            return sum(s for p, s in side.items() if p >= price - 1e-12)
        return sum(s for p, s in side.items() if p <= price + 1e-12)

    def sweep(self, sell: bool, qty: float, limit: float | None = None) -> tuple[float, float | None, bool]:
        """sell なら買いの板を上から食う。limit (値幅制限) の外は食わない。戻り値: (食えた量, 平均値, 板の底まで食ったか)"""
        lv = sorted(self.bids.items(), reverse=True) if sell else sorted(self.asks.items())
        got = val = 0.0
        for p, s in lv:
            if limit is not None and ((sell and p < limit) or (not sell and p > limit)):
                return got, (val / got if got > 0 else None), False
            take = min(s, qty - got)
            got += take
            val += take * p
            if got >= qty - 1e-12:
                return got, val / got, False
        return got, (val / got if got > 0 else None), True


def floor_to(x: float, step: float) -> float:
    return round(math.floor(x / step + 1e-9) * step, 12)


def ceil_to(x: float, step: float) -> float:
    return round(math.ceil(x / step - 1e-9) * step, 12)
