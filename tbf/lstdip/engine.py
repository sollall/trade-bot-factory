"""売買の判断 (通信も保存もしない)。条件は docs/lstdip.md の「決めごと」。過去データで試したときと同じ値に固定してある。"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Optional

DAY = 86400


@dataclass(frozen=True)
class Rules:
    dip: float = 0.02  # 基準よりこれだけ安ければ合図。買うのも、自分の全量の平均価格でこれだけ安いときだけ
    exit_gap: float = 0.003  # 全量を基準のこの差以内で売れるなら売る
    delay_sec: float = 24  # 合図から注文が通るまでとみなす時間
    retry_sec: float = 120  # 買えなかった合図の後、次に試すまで
    max_hold_sec: float = 7 * DAY  # 戻らなければこの時間で売る
    ref_days: int = 7
    min_ref_days: int = 3


def reference(daily: dict[int, list[float]], ts: float, rules: Rules) -> Optional[float]:
    """基準の値段: 前日までの 7 日の、日ごとの中央値の中央値。当日は使わない (先読みと、暴落自身に引きずられるのを避ける)"""
    d = int(ts // DAY)
    m = [median(daily[k]) for k in range(d - rules.ref_days, d) if daily.get(k)]
    return median(m) if len(m) >= rules.min_ref_days else None


def discount(paid: float, got: Optional[float], ref: float) -> Optional[float]:
    """got 個を paid で買ったときの、基準に対する割引"""
    return 1 - paid / got / ref if got else None


@dataclass
class Signal:
    ts: float
    ref: float
    paid: float  # quote トークンの量
    first_disc: Optional[float]  # 合図のときに全量を買えたとしたら


@dataclass
class Position:
    ts: float
    ref: float
    paid: float
    got: float
    usd: float  # 払ったトークン 1 単位のドル価格 (買った時点)
    gas_usd: float
    exit_since: Optional[float] = None  # 売れる値段になった時刻


@dataclass
class Decision:
    action: str  # none / signal / wait / missed / open / hold / exit_wait / close / timeout / stuck
    disc: Optional[float] = None


def on_flat(
    ts: float, spot_disc: float, full_disc: Optional[float], sig: Optional[Signal], last_try: float, rules: Rules
) -> Decision:
    """建玉がないとき。spot_disc は少額、full_disc は自分の全量での割引"""
    if sig is None:
        if spot_disc >= rules.dip and ts - last_try >= rules.retry_sec:
            return Decision("signal", full_disc)
        return Decision("none", full_disc)
    if ts - sig.ts < rules.delay_sec:
        return Decision("wait", full_disc)
    # 基準は合図のときの値で見る。割引も同じ基準で計算したものを渡すこと
    return Decision("open" if full_disc is not None and full_disc >= rules.dip else "missed", full_disc)


def on_position(ts: float, sell_out: Optional[float], pos: Position, rules: Rules) -> Decision:
    """建玉があるとき。sell_out は全量をいま売って受け取る量。pos.exit_since を書き換える"""
    if ts - pos.ts >= rules.max_hold_sec:
        # 売り先が空なら売れたことにしない。売れるまで持ち続け、集計では価値 0 として数える
        return Decision("timeout" if sell_out else "stuck")
    if sell_out is None or sell_out < pos.got * pos.ref * (1 - rules.exit_gap):
        pos.exit_since = None
        return Decision("hold")
    if pos.exit_since is None:
        pos.exit_since = ts
        return Decision("exit_wait")
    return Decision("close" if ts - pos.exit_since >= rules.delay_sec else "exit_wait")


def pnl_usd(pos: Position, sell_out: float, exit_gas_usd: float) -> float:
    return (sell_out - pos.paid) * pos.usd - pos.gas_usd - exit_gas_usd
