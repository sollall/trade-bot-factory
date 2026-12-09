"""
置きっぱなしの指値 (はしご) の仮想売買。チェーンに触らない純粋な計算。

同じ組のプールが 2 つあるとき、厚い方を「基準」、薄い方を「置く先」にする。
基準の値段の上下に、片側だけの集中流動性 (= プールに置く指値) を 1 本ずつ置いたことにして、
薄いプールの実際の Swap の列から、刺さったか・回収が着くまで残ったかを判定する。

  買い: 基準 × (1 - offset - width) 〜 基準 × (1 - offset) にクオートを置く
  売り: 基準 × (1 + offset) 〜 基準 × (1 + offset + width) にアルトを置く
  基準が recenter_pct 動いたら置き直す。基準は react_delay_sec 前までの値段しか見えない
  刺さったら react_delay_sec 後に外し、持ったぶんをそのときの基準の値段で手仕舞う
  外すまでに薄いプールの値段が戻っていれば、注文は元のトークンに戻る (手数料だけ入る)

値段は「アルト 1 枚あたりのクオート」(人が読む単位)。ティック間隔への丸めはしていない。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Callable, Optional

BUY, SELL = "buy", "sell"


@dataclass(frozen=True)
class Params:
    # 片側に置く額 (クオート建て。売り側は、同じ額ぶんのアルトを置く)
    order_amount: float = 100.0
    # 基準の値段から注文の手前の端までの距離
    offset_pct: float = 0.01
    # 注文の幅 (手前の端から奥の端まで)
    width_pct: float = 0.02
    # 基準がこれだけ動いたら置き直す
    recenter_pct: float = 0.005
    # 見てから自分の tx が着くまでの秒数 (置き直しにも回収にもかかる)
    react_delay_sec: float = 12.0
    # 手仕舞いの費用 (基準のプールの手数料と滑り)
    unwind_cost_pct: float = 0.001
    # tx 1 本のガス代 (クオート建て)。仮想売買には使わず、集計で見積もりを出すときだけ使う (0 = 出さない)
    gas_per_tx: float = 0.0

    def validate(self) -> None:
        if self.order_amount <= 0 or self.react_delay_sec <= 0:
            raise ValueError("order_amount / react_delay_sec は正")
        if not 0 < self.offset_pct < 1 or not 0 < self.width_pct < 1 or self.offset_pct + self.width_pct >= 1:
            raise ValueError("offset_pct / width_pct は 0 と 1 の間で、合計は 1 未満")
        if self.recenter_pct <= 0 or self.unwind_cost_pct < 0 or self.gas_per_tx < 0:
            raise ValueError("recenter_pct は正、unwind_cost_pct / gas_per_tx は 0 以上")


@dataclass(frozen=True)
class Fill:
    """
    注文に 1 回触れたぶんの結果。outcome:
      filled  回収が着いたとき、まだ約定が残っていた (一部だけのこともある)。基準の値段で手仕舞った
      bounced 回収が着く前に値段が戻り、注文が元のトークンに戻っていた (手数料だけ入る)
    """

    pair: str
    side: str
    ts: float
    block: int
    tx: str
    # 注文を置いたときに見えていた基準の値段と、触れた瞬間の本当の基準の値段 (同じブロックの動きも含む)
    center: float
    ref_at_touch: float
    # 触れたスワップのクオートの量と、回収までの間に一番深く入った値段
    hit_quote: float
    extreme_price: float
    outcome: str
    # 値段が注文の外まで戻ったのが何ブロック後か (0 = 同じブロック、-1 = 回収までに戻らなかった)
    back_blocks: int
    # 一番深いところまでで約定していた額と、回収のときに残っていた額 (クオート建て)
    touched_quote: float
    filled_quote: float
    entry_price: Optional[float]
    ref_at_exit: float
    fees_quote: float
    # プールに置く指値の損益 (手数料込み・ガス代抜き)
    pnl_quote: float
    # 値段が戻っても約定が残る型の指値だった場合の損益 (上限の目安。ガス代抜き)
    keep_pnl_quote: float


@dataclass
class _Pos:
    side: str
    lo: float
    hi: float
    liq: float  # 自分の流動性 × 既存の流動性との分け合いの割合
    center: float
    ref_at_touch: float
    ts: float
    block: int
    tx: str
    hit_quote: float
    extreme: float
    deadline: float
    back_blocks: int = -1


class LadderSim:
    """組 1 つぶんの状態機械。触れてから回収が着くまでは、新しい注文を置かない"""

    def __init__(self, params: Params, pair: str, fee: float, on_fill: Callable[[Fill], None]) -> None:
        params.validate()
        self.p, self.pair, self.fee, self.on_fill = params, pair, fee, on_fill
        self.refs: list[tuple[float, float]] = []  # (時刻, 基準の値段)。古い順
        self.thin: Optional[float] = None
        self.center: Optional[float] = None
        self.buy_on = self.sell_on = False
        self.pos: Optional[_Pos] = None
        # 置いた・置き直した回数 (1 回につき、外す tx と置く tx のガス代がかかる)
        self.placements = 0

    # ---- 入力 ----

    def on_ref(self, ts: float, price: float) -> None:
        self.on_time(ts)
        self.refs.append((ts, price))

    def on_thin(self, ts: float, price: float, block: int = 0, tx: str = "", quote_amount: float = 0.0) -> None:
        self.on_time(ts)
        p0, self.thin = self.thin, price
        if p0 is None:
            # 最初の値段。基準が見えていれば、すぐ置く
            self._place(ts, price)
            return
        pos = self.pos
        if pos is not None:
            if pos.side == BUY:
                pos.extreme = min(pos.extreme, price)
                back = price >= pos.hi
            else:
                pos.extreme = max(pos.extreme, price)
                back = price <= pos.lo
            if back and pos.back_blocks < 0:
                pos.back_blocks = block - pos.block
            return
        self._place(ts, p0)
        if self.center is None or price == p0:
            return
        c, p = self.center, self.p
        if price < p0 and self.buy_on and price < c * (1 - p.offset_pct):
            self._touch(BUY, c * (1 - p.offset_pct - p.width_pct), c * (1 - p.offset_pct), ts, p0, price, block, tx, quote_amount)
        elif price > p0 and self.sell_on and price > c * (1 + p.offset_pct):
            self._touch(SELL, c * (1 + p.offset_pct), c * (1 + p.offset_pct + p.width_pct), ts, p0, price, block, tx, quote_amount)

    def on_time(self, now: float) -> None:
        """now までに過ぎた回収の期限を処理する"""
        if self.pos is not None and self.pos.deadline <= now:
            self._withdraw()

    def close(self) -> None:
        """設定の変更や停止で、このはしごを畳む。持っている約定があれば今の値段で外して記録する"""
        if self.pos is not None:
            self._withdraw()

    # ---- 中身 ----

    def _seen(self, ts: float) -> Optional[float]:
        """ts の時点で bot に見えていた基準の値段 (react_delay_sec 前までのもの)"""
        cut, seen, keep = ts - self.p.react_delay_sec, None, 0
        for i, (t, price) in enumerate(self.refs):
            if t > cut:
                break
            seen, keep = price, i
        del self.refs[:keep]
        return seen

    def _place(self, ts: float, thin: float) -> None:
        seen = self._seen(ts)
        if seen is None:
            return
        if self.center is not None and abs(seen / self.center - 1) <= self.p.recenter_pct:
            return
        self.center = seen
        self.placements += 1
        # 片側だけの注文は、今の値段がその外にあるときしか置けない
        self.buy_on = thin >= seen * (1 - self.p.offset_pct)
        self.sell_on = thin <= seen * (1 + self.p.offset_pct)

    def _touch(self, side: str, lo: float, hi: float, ts: float, p0: float, p1: float, block: int, tx: str, quote_amount: float) -> None:
        q = self.p.order_amount
        if side == BUY:
            mine = q / (math.sqrt(hi) - math.sqrt(lo))
            pool_quote = quote_amount  # 下げのスワップではクオートが出ていく (手数料は入る側にかかる)
        else:
            mine = (q / self.center) / (1 / math.sqrt(lo) - 1 / math.sqrt(hi))
            pool_quote = quote_amount * (1 - self.fee)
        # そのスワップが通った区間の、既存の流動性。自分のぶんと分け合う
        share = 1.0
        if pool_quote > 0:
            theirs = pool_quote / abs(math.sqrt(p0) - math.sqrt(p1))
            share = theirs / (theirs + mine)
        self.pos = _Pos(
            side=side, lo=lo, hi=hi, liq=mine * share, center=self.center, ref_at_touch=self.refs[-1][1],
            ts=ts, block=block, tx=tx, hit_quote=quote_amount, extreme=p1, deadline=ts + self.p.react_delay_sec,
        )

    def _amounts(self, pos: _Pos, price: float) -> tuple[float, float]:
        """値段が price のとき、注文のうち約定しているぶん (クオート, アルト)"""
        c = math.sqrt(min(max(price, pos.lo), pos.hi))
        if pos.side == BUY:
            return pos.liq * (math.sqrt(pos.hi) - c), pos.liq * (1 / c - 1 / math.sqrt(pos.hi))
        return pos.liq * (c - math.sqrt(pos.lo)), pos.liq * (1 / math.sqrt(pos.lo) - 1 / c)

    def _withdraw(self) -> None:
        pos, ref, cost = self.pos, self.refs[-1][1], self.p.unwind_cost_pct
        sign = 1 if pos.side == BUY else -1
        quote, alt = self._amounts(pos, self.thin)
        max_quote, max_alt = self._amounts(pos, pos.extreme)
        # 行きに通ったぶんと、戻りに通ったぶんの手数料
        fees = self.fee * (2 * max_quote - quote)

        def unwind(q: float, a: float) -> float:
            # 買い: アルトを基準の値段で売る。売り: 売ったアルトを基準の値段で買い戻す
            return sign * (a * ref * (1 - sign * cost) - q)

        self.on_fill(
            Fill(
                pair=self.pair, side=pos.side, ts=pos.ts, block=pos.block, tx=pos.tx,
                center=pos.center, ref_at_touch=pos.ref_at_touch, hit_quote=pos.hit_quote, extreme_price=pos.extreme,
                outcome="filled" if quote > 0 else "bounced", back_blocks=pos.back_blocks,
                touched_quote=max_quote, filled_quote=quote, entry_price=quote / alt if alt > 0 else None,
                ref_at_exit=ref, fees_quote=fees, pnl_quote=unwind(quote, alt) + fees, keep_pnl_quote=unwind(max_quote, max_alt),
            )
        )
        # 外したので、次のスワップで置き直す
        self.pos, self.center = None, None


def with_overrides(params: Params, overrides: dict) -> Params:
    """設定やコマンドラインの値で上書きする (型は元の値に合わせる)"""
    out = {}
    for k, v in overrides.items():
        if not hasattr(params, k):
            raise ValueError(f"unknown param {k}")
        out[k] = type(getattr(params, k))(v)
    return replace(params, **out)
