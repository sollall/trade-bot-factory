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
    max_back_loss: float = 0.02  # 買った直後に全量を売り戻すとこれより損するなら、出口が薄いので買わない
    max_ref_gap: float = 0.01  # 基準そのものが発行元の価値よりこれより安いなら、下がったままのトークンなので買わない
    size_days: int = 3  # 対象に入れるかを決めるために、ふだんの厚みを見る日数 (当日は使わない)
    min_size_days: int = 2


def big_enough(losses: list[float], rules: Rules) -> bool:
    """ふだん、全額を基準の近く (exit_gap 以内) で売れているプールか。losses は前日までの、日ごとの売りの損。
    暴落の最中は一時的に薄くなるので、当日の厚みでは決めない (買う直前の厚みは blocked が見る)"""
    return len(losses) >= rules.min_size_days and median(losses) <= rules.exit_gap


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


def blocked(ref: float, fair: Optional[float], paid: float, got: float, back: Optional[float], rules: Rules) -> Optional[str]:
    """値段は足りているが買わない理由。買ってよければ None。fair は発行元の価値、back は全量を一番高い所で売り戻した量"""
    if fair is None:
        return "norate"
    if ref < fair * (1 - rules.max_ref_gap):
        return "stale"
    if paid / got > fair * (1 - rules.dip):
        return "rich"  # 基準が発行元の価値より高く、実は 2% も安くない
    if back is None or back < paid * (1 - rules.max_back_loss):
        return "thin"
    return None


def expected_usd(ref: float, paid: float, got: float, usd: float, gas_usd: float, rules: Rules) -> float:
    """売ってよい値段 (基準の exit_gap 下) まで戻ったとして、今のガス代で往復したときに残るドル"""
    return (got * ref * (1 - rules.exit_gap) - paid) * usd - 2 * gas_usd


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


def spot_pnl_usd(pos: Position, sell_out: float, usd_now: float, exit_gas_usd: float) -> float:
    """持っている間の ETH・BTC の値動きも入れた、ドルでの損益 (値下がりを打ち消す売りをしない場合)"""
    return sell_out * usd_now - pos.paid * pos.usd - pos.gas_usd - exit_gas_usd


def pnl_usd(pos: Position, sell_out: float, exit_gas_usd: float) -> float:
    """ETH・BTC の値動きを除いた損益"""
    return (sell_out - pos.paid) * pos.usd - pos.gas_usd - exit_gas_usd
