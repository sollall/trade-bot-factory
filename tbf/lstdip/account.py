"""チェーン 1 本ぶんの paper 口座。元本 1 回ぶんで、一度に 1 つだけ持つ。成績を出すだけで、見張りの売買の判断には使わない。

見張り (trades) は、同時に当たったプールを全部買ったことにして記録する。口座は実際の注文と同じように、
合図の時に資金が空いていれば 1 つだけ選び (予約)、結果が出るまでほかは選ばない。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional

from tbf.lstdip.chain import Route
from tbf.lstdip.engine import Rules
from tbf.lstdip.store import Store

# ドルから ETH・BTC に替えて、売った後にドルへ戻す費用 (往復)。ドル価格を読んでいるプールの手数料 0.05%・0.3% の 2 回ぶん
CONVERT = {"ETH": 0.001, "BTC": 0.006}
# 口座が払えるもの。rETH や cbBTC で払う組は、払う側だけが値下がりすると見かけの利益になるので取らない
PAY = {"ETH", "WETH", "WBTC"}
STUCK_SEC = 3600  # 期限を過ぎてから、これだけ続けて売り先が無ければ全損とみなす (1 回読めなかっただけで全損にしない)


def net_pnl(pnl: float, conversion: float, buy_gas: float, sell_gas: float) -> float:
    """見張りの損益は売買ガス代を控除済み。口座は両替手数料と両替 2 回ぶんのガス代をさらに引く。"""
    return pnl - conversion - buy_gas - sell_gas


def trade_pnl(x: sqlite3.Row, dead: bool = False) -> Optional[float]:
    """ドルで見た損益。ETH・BTC の値動き、ガス代、両替の費用 (両替のガス代は、売り買いと同じとみなす) を入れる。
    保有中はいま売った場合。値段が分からなければ None。dead なら売り先なしの全損"""
    if x["close_ts"]:
        return None if x["usd_now"] is None else net_pnl(x["spot_pnl_usd"], x["account_cost"], x["open_gas_usd"], x["close_gas_usd"])
    if x["last_mark"] is None and not dead:
        return None
    return (x["last_mark"] or 0.0) * (x["usd_now"] or 0.0) - x["paid"] * x["usd"] - x["account_cost"] - 4 * x["open_gas_usd"]


@dataclass
class Sig:
    """合図の時に、全額で買えたとした場合"""

    id: int
    route: Route
    size: int
    paid: float
    got: float
    ref: float
    disc: float


class Account:
    def __init__(self, store: Store, chain: str, size: int, rules: Rules = Rules()) -> None:
        self.store, self.chain, self.size, self.rules = store, chain, size, rules
        self.dead_since: dict[int, int] = {}  # 期限を過ぎて売り先が無い売買 → 最初に無かった時刻
        self.order: Optional[int] = None  # 資金を予約している合図の番号
        # まだ一度も読めていなくても、一覧に行が出るように先に作る
        store.run("INSERT OR IGNORE INTO account(chain, capital, peak, max_dd) VALUES (?,?,?,0)", chain, size, size)

    def trades(self) -> list[sqlite3.Row]:
        return trades(self.store, self.chain)

    def candidates(self, signals: list[Sig]) -> list[Sig]:
        """同じ回に出た合図のうち、口座が注文を出せるもの。その時点で安い順。資金が空いていなければ無し"""
        (a,) = self.store.rows("SELECT * FROM account WHERE chain = ?", self.chain)
        if self.order is not None or any(not x["close_ts"] or x["usd_now"] is None for x in self.trades()):
            return []
        ok = [x for x in signals if x.disc >= self.rules.dip and x.size == self.size == a["capital"] and x.route.quote.upper() in PAY]
        return sorted(ok, key=lambda x: -x.disc)

    def cost(self, sid: int, r: Route, size: int) -> Optional[float]:
        """この合図の買いが口座のものなら、両替の費用。違えば None"""
        return CONVERT[r.unit] * size if sid == self.order else None

    def done(self, sid: int) -> None:
        if sid == self.order:
            self.order = None

    def observe(self, ts: int, usd: Optional[dict[str, float]]) -> None:
        """評価額・最高値・最大の下げを書く。usd はいまのドル価格 (古ければ None)。
        1 つでも値段が分からなければ、評価額は空にする (最高値と最大の下げは残す)"""
        self.store.run("UPDATE account SET started_ts = ? WHERE chain = ? AND started_ts IS NULL", ts, self.chain)
        (a,) = self.store.rows("SELECT * FROM account WHERE chain = ?", self.chain)
        mine = self.trades()
        if a["capital"] != self.size and self.order is None and all(x["close_ts"] and x["usd_now"] is not None for x in mine):
            # 設定の金額が変わった。違う元本の成績をつなげず、口座を新しく始める (見張りの記録は残る)
            self.store.run("UPDATE account SET started_ts = ?, capital = ?, peak = ?, max_dd = 0 WHERE chain = ?", ts, self.size, self.size, self.chain)
            (a,), mine = self.store.rows("SELECT * FROM account WHERE chain = ?", self.chain), []
        if usd:
            for x in mine:
                if x["close_ts"] and x["usd_now"] is None:  # ドル価格が古い間に売った分。読めた時の値段でドルに戻したとみなす
                    now = usd[self._unit(x)]
                    spot = x["sold"] * now - x["paid"] * x["usd"] - x["open_gas_usd"] - x["close_gas_usd"]
                    self.store.run("UPDATE trades SET usd_now = ?, spot_pnl_usd = ? WHERE id = ?", now, spot, x["id"])
            mine = self.trades()
        self.dead_since = {x["id"]: self.dead_since.get(x["id"], ts) for x in mine if not x["close_ts"] and x["reason"] == "stuck"}
        pnl = [trade_pnl(x, ts - self.dead_since.get(x["id"], ts) >= STUCK_SEC) for x in mine]
        if None in pnl or (not usd and any(not x["close_ts"] for x in mine)):
            self.store.run("UPDATE account SET equity = NULL, updated_ts = ? WHERE chain = ?", ts, self.chain)
            return
        equity = a["capital"] + sum(x for x in pnl if x is not None)
        peak = max(a["peak"], equity)
        self.store.run("UPDATE account SET equity = ?, peak = ?, max_dd = ?, updated_ts = ? WHERE chain = ?", equity, peak, max(a["max_dd"], 1 - equity / peak), ts, self.chain)

    def _unit(self, x: sqlite3.Row) -> str:
        return "BTC" if x["route"].rsplit("/", 1)[-1].upper() == "WBTC" else "ETH"


def trades(store: Store, chain: str) -> list[sqlite3.Row]:
    """口座が取った売買 (いまの口座を始めてからの分)"""
    return store.rows(
        "SELECT t.* FROM trades t JOIN account a ON a.chain = ? WHERE t.account_cost IS NOT NULL AND t.route LIKE ? AND t.open_ts >= a.started_ts ORDER BY t.open_ts",
        chain, f"{chain}:%",
    )
