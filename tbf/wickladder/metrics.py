"""
wickladder の数字を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。127.0.0.1 でだけ待ち受ける。

損益・触れた回数・置き直しの回数は、起動のときに CSV から読み直して続きから数える (再起動しても 0 に戻らない)。
いま設定にある置き方だけを出す (外した置き方の記録は CSV と report で見る)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from tbf.promtext import Lines
from tbf.wickladder.report import TX_PER_PLACEMENT, TX_PER_TOUCH, read_csv, read_placements
from tbf.wickladder.sim import BUY, SELL, Fill

if TYPE_CHECKING:
    from tbf.wickladder.__main__ import Fleet

OUTCOMES = ("filled", "bounced")


@dataclass
class LadderTotals:
    touches: dict[tuple[str, str], int] = field(default_factory=dict)  # (side, outcome) -> 回数
    pnl: float = 0.0
    keep_pnl: float = 0.0
    filled_quote: float = 0.0
    placements: int = 0
    last_touch_ts: float | None = None

    @property
    def n_touches(self) -> int:
        return sum(self.touches.values())


class Stats:
    """置き方ごとの累計 (CSV と同じ数字)。設定の読み直しに失敗した回数も持つ"""

    def __init__(self) -> None:
        self.ladders: dict[str, LadderTotals] = {}
        self.reload_errors = 0

    @classmethod
    def load(cls, csv_path: str) -> "Stats":
        s = cls()
        for r in read_csv(csv_path):
            s._add(r["pair"], r["side"], r["outcome"], float(r["ts"]), float(r["pnl_quote"]), float(r["keep_pnl_quote"]), float(r["filled_quote"]))
        for name, n in read_placements(csv_path).items():
            s.add_placements(name, n)
        return s

    def get(self, name: str) -> LadderTotals:
        return self.ladders.setdefault(name, LadderTotals())

    def add_fill(self, f: Fill) -> None:
        self._add(f.pair, f.side, f.outcome, f.ts, f.pnl_quote, f.keep_pnl_quote, f.filled_quote)

    def add_placements(self, name: str, count: int) -> None:
        self.get(name).placements += count

    def _add(self, name: str, side: str, outcome: str, ts: float, pnl: float, keep: float, filled: float) -> None:
        t = self.get(name)
        t.touches[(side, outcome)] = t.touches.get((side, outcome), 0) + 1
        t.pnl += pnl
        t.keep_pnl += keep
        t.filled_quote += filled
        t.last_touch_ts = ts if t.last_touch_ts is None else max(t.last_touch_ts, ts)


def render(fleet: "Fleet", stats: Stats, now: Callable[[], float] = time.time) -> str:
    out = Lines()
    m = out.metric
    m("wickladder_up", "wickladder が動いている", "gauge", [({}, 1)])
    m("wickladder_scrape_timestamp_seconds", "この数字を作った時刻", "gauge", [({}, round(now(), 3))])
    if fleet.cfg is not None:
        m("wickladder_poll_interval_seconds", "チェーンを見に行く間隔", "gauge", [({}, fleet.cfg.poll_interval_sec)])
    m("wickladder_config_reload_errors_total", "設定を読み直せなかった回数 (前の設定のまま続けている)", "counter", [({}, stats.reload_errors)])

    p_info, p_block, p_ok, p_swaps, p_errs, p_ref, p_thin = [], [], [], [], [], [], []
    l_info, l_center, l_order, l_hold, l_touch, l_pnl, l_keep, l_filled, l_place, l_gas, l_last = ([] for _ in range(11))
    for pair, r in fleet.runners.items():
        q = r.thin.quote_symbol
        o = {"pair": pair}
        p_info.append(({**o, "chain": r.cfg.chain, "alt": r.thin.alt_symbol, "quote": q, "thin_fee_pct": f"{r.thin.fee / 1e4:g}", "ref_fee_pct": f"{r.ref.fee / 1e4:g}"}, 1))
        p_block.append((o, r.cursor))
        p_swaps.append((o, r.swaps))
        p_errs.append((o, r.errors))
        if r.last_ok is not None:
            p_ok.append((o, round(r.last_ok, 3)))
        if r.last_ref is not None:
            p_ref.append((o, r.last_ref[1]))
        if r.last_thin is not None:
            p_thin.append((o, r.last_thin[1]))
        for name, lad in r.ladders.items():
            p, sim = lad.params, lad.sim
            lo = {"ladder": name, "pair": pair}
            lq = {**lo, "quote": q}
            l_info.append((
                {**lo, "variant": name.split("/", 1)[1] if "/" in name else "", "order_amount": f"{p.order_amount:g}",
                 "offset_pct": f"{p.offset_pct * 100:g}", "width_pct": f"{p.width_pct * 100:g}",
                 "recenter_pct": f"{p.recenter_pct * 100:g}", "react_delay_sec": f"{p.react_delay_sec:g}"},
                1,
            ))
            l_hold.append((lo, 1 if sim.pos is not None else 0))
            if sim.center is not None:
                l_center.append((lo, sim.center))
                if sim.pos is None:
                    c = sim.center
                    if sim.buy_on:
                        l_order.append(({**lo, "side": BUY, "edge": "near"}, c * (1 - p.offset_pct)))
                        l_order.append(({**lo, "side": BUY, "edge": "far"}, c * (1 - p.offset_pct - p.width_pct)))
                    if sim.sell_on:
                        l_order.append(({**lo, "side": SELL, "edge": "near"}, c * (1 + p.offset_pct)))
                        l_order.append(({**lo, "side": SELL, "edge": "far"}, c * (1 + p.offset_pct + p.width_pct)))
            t = stats.get(name)
            for side in (BUY, SELL):
                for oc in OUTCOMES:
                    l_touch.append(({**lo, "side": side, "outcome": oc}, t.touches.get((side, oc), 0)))
            l_pnl.append((lq, round(t.pnl, 8)))
            l_keep.append((lq, round(t.keep_pnl, 8)))
            l_filled.append((lq, round(t.filled_quote, 8)))
            l_place.append((lo, t.placements))
            l_gas.append((lq, round(p.gas_per_tx * (TX_PER_PLACEMENT * t.placements + TX_PER_TOUCH * t.n_touches), 8)))
            if t.last_touch_ts is not None:
                l_last.append((lo, round(t.last_touch_ts, 3)))

    m("wickladder_pair_info", "組のチェーン・トークン・プールの手数料 (%)", "gauge", p_info)
    m("wickladder_pair_last_block", "ここまで読んだブロック", "gauge", p_block)
    m("wickladder_pair_last_ok_timestamp_seconds", "最後にチェーンを読み終えた時刻", "gauge", p_ok)
    m("wickladder_pair_swaps_total", "起動してから読んだ薄いプールのスワップの数", "counter", p_swaps)
    m("wickladder_pair_errors_total", "起動してからのエラーの回数 (RPC の不調など)", "counter", p_errs)
    m("wickladder_pair_ref_price", "基準 (厚いプール) の最後の値段。アルト 1 枚あたりのクオート", "gauge", p_ref)
    m("wickladder_pair_thin_price", "置く先 (薄いプール) の最後の値段。アルト 1 枚あたりのクオート", "gauge", p_thin)
    m("wickladder_ladder_info", "置き方のパラメータ (% は 100 倍した値)", "gauge", l_info)
    m("wickladder_ladder_center_price", "注文を置いたときの基準の値段", "gauge", l_center)
    m("wickladder_ladder_order_price", "置いている注文の端 (near = 基準に近い端、far = 奥の端)。触れて回収待ちの間は出さない", "gauge", l_order)
    m("wickladder_ladder_holding", "1 なら注文に触れて、回収を待っている", "gauge", l_hold)
    m("wickladder_ladder_touches_total", "注文に触れた回数 (filled = 回収のとき約定が残っていた、bounced = 戻っていた)。CSV と同じ累計", "counter", l_touch)
    m("wickladder_ladder_pnl_quote", "プールに置く指値の損益の累計 (手数料込み・ガス代抜き、組のクオート建て。減ることもある)", "gauge", l_pnl)
    m("wickladder_ladder_keep_pnl_quote", "値段が戻っても約定が残る型だった場合の損益の累計 (上限の目安)", "gauge", l_keep)
    m("wickladder_ladder_filled_quote_total", "回収のとき残っていた約定の額の累計 (組のクオート建て)", "counter", l_filled)
    m("wickladder_ladder_placements_total", "注文を置いた・置き直した回数の累計", "counter", l_place)
    m("wickladder_ladder_gas_quote_total", "ガス代の見積もりの累計 (gas_per_tx × tx の本数。gas_per_tx が 0 なら 0)", "counter", l_gas)
    m("wickladder_ladder_last_touch_timestamp_seconds", "最後に注文に触れた時刻", "gauge", l_last)
    return out.text()
