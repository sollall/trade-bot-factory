"""価格差 bot 共通の paper 成績。注文判断・証拠金の計算には使わない。"""

from __future__ import annotations

import math
from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tbf.pdxgap.strategy import Engine, Episode

CAPITAL_USD = 1_000.0
MARK_MAX_AGE_MS = 120_000


def open_pnl(eng: Engine, ep: Episode, now: int) -> float | None:
    """両脚を評価できるときだけ返す。決済時に除外されるヘッジ価格不明分も使わない。"""
    info = eng.markets.get(ep.market)
    mark = eng.md.marks.get(ep.market)
    stamp = eng.md.mark_times.get(ep.market)
    if info is None or ep.hedge_unknown_qty or not mark or mark <= 0 or stamp is None:
        return None
    if not 0 <= now - stamp <= MARK_MAX_AGE_MS:
        return None
    # bookTicker は参照時に初めて解読される。観測用の読み取りで売買や状態保存を止めない。
    try:
        quote = eng.md.bn_quote(info.bn)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not quote or not 0 < quote.bid <= quote.ask or not 0 <= now - quote.t <= eng.cfg.max_ref_age_sec * 1000:
        return None
    value = eng.unrealized(ep)
    return value if value is not None and math.isfinite(value) else None


class PaperAccount:
    """約定と定期観測で更新。再起動では古い評価額を表示せず、最高値と最大 DD を引き継ぐ。"""

    def __init__(self, now: int, saved: dict | None = None):
        saved = saved or {}
        self.started_ms = saved.get("started_ms", now)
        self.capital = saved.get("capital_usd", CAPITAL_USD)
        self.peak = saved.get("peak_equity_usd", self.capital)
        self.max_dd = saved.get("max_drawdown_ratio", 0.0)
        self.updated_ms = now
        self.equity: float | None = None
        self.unrealized: float | None = None
        self._errors: deque[tuple[int, int]] = deque()
        self._previous_errors = 0

    def observe(self, eng: Engine) -> None:
        self.updated_ms = eng.sched.now
        pnl = 0.0
        for ep in eng.episodes.values():
            if eng.left_out(ep):
                continue  # 何件外したかは gap_paper_left_out に出す
            value = eng.account_mark(ep, self.updated_ms)
            if value is None:
                self.equity = self.unrealized = None
                return
            pnl += value
        self.unrealized = pnl
        self.equity = self.capital + eng.totals.pnl + pnl
        self.peak = max(self.peak, self.equity)
        self.max_dd = max(self.max_dd, 1 - self.equity / self.peak)

    def errors_1h(self, now: int, total: int) -> int:
        """起動後の累積カウンタの増分を収集時刻で集計する。"""
        if total > self._previous_errors:
            self._errors.append((now, total - self._previous_errors))
        self._previous_errors = total
        while self._errors and self._errors[0][0] <= now - 3_600_000:
            self._errors.popleft()
        return sum(n for _, n in self._errors)

    def snapshot(self) -> dict:
        return {
            "started_ms": self.started_ms, "updated_ms": self.updated_ms, "capital_usd": self.capital,
            "peak_equity_usd": self.peak, "max_drawdown_ratio": self.max_dd,
            "equity_usd": self.equity, "unrealized_usd": self.unrealized,
        }
