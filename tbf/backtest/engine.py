"""
汎用バックテスト (複数銘柄・現物 / 先物・ファンディング・清算)。

足 i の確定時に戦略を評価し、足 i+1 の始値で約定させる (先読みなし)。各足で:
  1. 前の足で決めた目標まで売買 (始値 + スリッページ)。気配 (Decision.quotes) を出す戦略なら、
     前の足で出した気配をこの足の始値・高値・安値と突き合わせて約定させる (置いた値段・メイカー料率)
  2. 足の高値 / 安値で先物の清算を判定
  3. 足の間に発生したファンディングを受け払い
  4. 終値で評価 → リスク判定 (違反したら停止) → 戦略 → 次の足の目標
"""

from __future__ import annotations

import asyncio
import bisect
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence, Union

from tbf.core.bot import Bot, Quote, Targets
from tbf.core.execution import Order, Transfer, execute_targets
from tbf.core.metrics import Metrics, compute_metrics
from tbf.core.portfolio import (
    Portfolio,
    apply_fill,
    effective_leverage,
    equity,
    limit_filled,
    liquidate_venue,
    liquidated_venues,
    quote_fills,
    settle_funding,
    simulate_fill,
)
from tbf.core.risk import check_risk, next_consecutive_losses, resume_delay_ms
from tbf.core.step import run_step, utc_day
from tbf.core.types import HOUR, TIMEFRAME_MS, Candle, EquityPoint, Fill, FundingPoint

YEAR_MS = 365 * 24 * HOUR

# 判断時刻ちょうどのファンディングを戦略に渡さない取得元。
# - Hyperliquid の記録時刻は毎時の少し後で、Worker は tick の予定時刻を endTime にして取るので、
#   その時刻の分は戦略に見えない (tbf/worker/runner.py:164-165)。
# - ちょうど毎時に記録された分も一律に外す近似である。取り直しで 1 分遅れた足は paper には見えるので差が残る。
# - Worker の取得上限 (endTime) を変えたら見直す。tests/test_funding_visibility.py が落ちて知らせる。
# - OKX は未確認なので従来どおり (判断時刻ちょうどの記録も渡す)。
FUNDING_HIDDEN_AT_DECISION = frozenset({"hyperliquid"})


@dataclass
class Halt:
    time: int
    reason: str


@dataclass
class Event:
    time: int
    kind: str  # enter | exit | rebalance | liquidation | halt | resume
    detail: str = ""


@dataclass
class BacktestResult:
    bot_id: str
    metrics: Metrics
    equity: list[EquityPoint]
    fills: list[Fill]
    halted: Optional[Halt]
    final: Portfolio
    events: list[Event] = field(default_factory=list)
    funding_income: float = 0.0
    fees: float = 0.0
    transfer_costs: float = 0.0
    bars_in_market: int = 0
    bars_total: int = 0
    # 指値 (order_type="limit") で出した注文の内訳
    limit_orders: int = 0
    limit_maker_fills: int = 0
    # 足の時間内に指値が約定せず、成行へ落とした / 見送った回数
    limit_fallbacks: int = 0
    limit_skips: int = 0

    @property
    def fallback_rate(self) -> Optional[float]:
        """指値のうち成行へ落ちた割合。指値を使っていなければ None"""
        return self.limit_fallbacks / self.limit_orders if self.limit_orders else None

    @property
    def apr(self) -> float:
        """年率換算リターン (複利)"""
        if len(self.equity) < 2 or self.equity[0].equity <= 0 or self.equity[-1].equity <= 0:
            return 0.0
        years = (self.equity[-1].time - self.equity[0].time) / YEAR_MS
        return (self.equity[-1].equity / self.equity[0].equity) ** (1 / years) - 1 if years > 0 else 0.0

    @property
    def price_pnl(self) -> float:
        """ファンディング・手数料・資金移動コスト以外の損益 (値動き・価格差の変化)"""
        m = self.metrics
        return m.end_equity - m.start_equity - self.funding_income + self.fees + self.transfer_costs

    def count(self, kind: str) -> int:
        return sum(1 for e in self.events if e.kind == kind)

    def summary(self) -> dict[str, Any]:
        m = self.metrics
        return {
            "end_equity": m.end_equity,
            "total_return": m.total_return,
            "apr": self.apr,
            "max_drawdown": m.max_drawdown,
            "sharpe": m.sharpe,
            "trades": m.trades,
            "win_rate": m.win_rate,
            "funding_income": self.funding_income,
            "fees": self.fees,
            "transfer_costs": self.transfer_costs,
            "price_pnl": self.price_pnl,
            "time_in_market": self.bars_in_market / self.bars_total if self.bars_total else 0.0,
            "limit_orders": self.limit_orders,
            "limit_maker_fills": self.limit_maker_fills,
            "limit_fallbacks": self.limit_fallbacks,
            "limit_skips": self.limit_skips,
            "fallback_rate": self.fallback_rate,
            "entries": self.count("enter"),
            "rebalances": self.count("rebalance"),
            "liquidations": self.count("liquidation"),
            "halted": self.halted.reason if self.halted else None,
            "halts": self.count("halt"),
            "resumes": self.count("resume"),
        }


def aligned_times(bars: Mapping[str, Sequence[Candle]]) -> list[int]:
    """全銘柄に足がそろっている時刻だけ使う"""
    sets = [set(c.time for c in cs) for cs in bars.values()]
    return sorted(set.intersection(*sets)) if sets else []


async def backtest_async(
    bot: Bot,
    bars: Mapping[str, Sequence[Candle]],
    funding: Optional[Mapping[str, Sequence[FundingPoint]]] = None,
    trade_from: Optional[int] = None,
    trade_until: Optional[int] = None,
) -> BacktestResult:
    """
    trade_from / trade_until (UTC ms) を指定すると、その間の足だけで売買・評価する。
    trade_from より前の足は、戦略に渡す履歴 (lookback) としてだけ使う。
    """
    insts = bot.instruments
    missing = set(insts) - set(bars)
    if missing:
        raise ValueError(f"{bot.id}: no candles for {sorted(missing)}")
    tf = TIMEFRAME_MS[bot.timeframe]
    times = aligned_times({a: bars[a] for a in insts})
    by_time = {a: {c.time: c for c in bars[a]} for a in insts}
    fund = {a: sorted((funding or {}).get(a, []), key=lambda f: f.time) for a in insts if insts[a].is_perp}
    fund_times = {a: [f.time for f in fs] for a, fs in fund.items()}
    fund_window = max(bot.lookback * tf, 30 * 24 * HOUR)

    pf = Portfolio.initial(bot.capital, insts[bot.primary].venue)
    state: dict[str, Any] = {}
    hist: dict[str, list[Candle]] = {a: [] for a in insts}
    res = BacktestResult(bot.id, compute_metrics([], []), [], [], None, pf)
    pending: Optional[Targets] = None
    # 前の足で戦略が出した気配 (この足のあいだ置いてある)
    pending_quotes: Optional[dict[str, Quote]] = None
    last_targets: Targets = {}
    day, day_start, peak, losses = "", bot.capital, bot.capital, 0
    resume_at: Optional[int] = None  # 停止中に自動で再開する時刻
    auto_resumes = 0  # 自動で再開した回数 (バックテストには人間の再開が無いので戻らない)
    premium = {a: 0.0 for a in fund}
    cur_time = 0
    cur_bar: dict[str, Candle] = {}

    async def fill_fn(o: Order) -> Optional[Fill]:
        inst = insts[o.alias]
        fees = inst.fees
        if inst.order_type != "limit":
            return simulate_fill(o.alias, o.side, o.qty, o.ref_price, cur_time, fees)  # type: ignore[arg-type]
        # 指値は「戦略が見た値段」(前の足の終値) に置き、この足 (= 1 時間) のあいだ待つ。
        # o.ref_price は執行する足の始値なので、寄りで走った分がそのまま未約定のリスクになる。
        bar = cur_bar[o.alias]
        post = hist[o.alias][-1].close if hist[o.alias] else o.ref_price
        res.limit_orders += 1
        if limit_filled(o.side, post, bar.low, bar.high):
            res.limit_maker_fills += 1
            return simulate_fill(o.alias, o.side, o.qty, post, cur_time, fees, "limit")  # type: ignore[arg-type]
        if inst.unfilled == "skip":
            res.limit_skips += 1
            return None
        # 待っても来なかったので成行へ落とす (足の終値 = 置いてから 1 時間後の値段)
        res.limit_fallbacks += 1
        return simulate_fill(o.alias, o.side, o.qty, bar.close, cur_time, fees)  # type: ignore[arg-type]

    async def transfer_fn(t: Transfer) -> bool:
        return True

    for t in times:
        if trade_until is not None and t + tf > trade_until:
            break
        bar = {a: by_time[a][t] for a in insts}
        if trade_from is not None and t < trade_from:
            # 助走: 履歴として積むだけ
            for a in insts:
                hist[a].append(bar[a])
            continue
        if not res.equity:
            res.equity.append(EquityPoint(t, bot.capital))
        cur_time = t
        cur_bar = bar
        was_flat = not pf.holdings

        # 1. 執行
        if pending is not None:
            rep = await execute_targets(bot, pf, {a: b.open for a, b in bar.items()}, pending, fill_fn, transfer_fn)
            for f in rep.fills:
                res.fills.append(f)
                res.fees += f.fee
                losses = next_consecutive_losses(losses, f)
            res.transfer_costs += rep.transfer_costs
            if was_flat and pf.holdings:
                res.events.append(Event(t, "enter"))
            elif not was_flat and not pf.holdings:
                res.events.append(Event(t, "exit"))
            pending = None

        # 1b. 前の足で出した気配の約定。指値の内訳 (limit_*) には「出した数 / 約定 / 約定せず消えた数」を入れる
        quote_filled: list[Fill] = []
        if pending_quotes:
            for a, q in pending_quotes.items():
                fs, posted, _rejected = quote_fills(a, q, bar[a], t, insts[a].fees)  # type: ignore[arg-type]
                res.limit_orders += posted
                res.limit_maker_fills += len(fs)
                res.limit_skips += posted - len(fs)
                for f in fs:
                    applied = apply_fill(pf, insts[a], f)
                    quote_filled.append(applied)
                    res.fills.append(applied)
                    res.fees += applied.fee
                    losses = next_consecutive_losses(losses, applied)
        pending_quotes = None

        # 2. 清算
        liquidated = False
        if any(insts[a].is_perp for a in pf.holdings):
            adverse = {a: (b.high if pf.qty(a) < 0 else b.low) for a, b in bar.items()}
            for venue in liquidated_venues(pf, insts, adverse):
                liquidate_venue(pf, insts, venue)
                res.events.append(Event(t, "liquidation", venue))
                liquidated = True

        # 3. ファンディング (t, t + tf] に発生した分
        t_end = t + tf
        for a, fs in fund.items():
            lo = bisect.bisect_right(fund_times[a], t)
            hi = bisect.bisect_right(fund_times[a], t_end)
            for f in fs[lo:hi]:
                premium[a] = f.premium
                res.funding_income += settle_funding(pf, insts[a], a, f.rate, bar[a].close / (1 + f.premium))

        # 4. 評価・リスク・戦略
        for a in insts:
            hist[a].append(bar[a])
        closes = {a: b.close for a, b in bar.items()}
        eq = equity(pf, insts, closes)
        d = utc_day(t_end)
        if d != day:
            day, day_start = d, res.equity[-1].equity if res.equity else eq
        res.equity.append(EquityPoint(t_end, eq))
        peak = max(peak, eq)
        res.bars_total += 1
        if pf.holdings:
            res.bars_in_market += 1

        if liquidated:
            # ヘッジが外れた残りは手仕舞う。戦略は次の足から再開
            pending, last_targets = {}, {}
            continue
        if res.halted:
            if resume_at is None or t_end < resume_at:
                continue
            if pf.holdings:  # 持ち高が残っている停止は自動では再開しない (Worker と同じ)
                resume_at = None
                continue
            # 自動の再開 (Worker の Store.auto_resume と同じく、日初だけ数え直す。ピークと連敗数はそのまま)
            res.events.append(Event(t_end, "resume", res.halted.reason))
            res.halted, resume_at = None, None
            day_start = eq
            auto_resumes += 1
        breach = check_risk(bot.risk, equity=eq, peak_equity=peak, day_start_equity=day_start, consecutive_losses=losses)
        if breach:
            res.halted = Halt(t_end, breach)
            res.events.append(Event(t_end, "halt", breach))
            delay = resume_delay_ms(bot.risk, breach, auto_resumes)
            resume_at = None if delay is None else t_end + delay
            if bot.risk.flatten_on_halt and pf.holdings:
                pending = {}
            continue
        if len(hist[bot.primary]) < bot.lookback:
            continue

        window = {a: hist[a][-bot.lookback :] for a in insts}
        fwin = {}
        for a, fs in fund.items():
            lo = bisect.bisect_right(fund_times[a], t_end - fund_window)
            if insts[a].price_venue in FUNDING_HIDDEN_AT_DECISION:
                hi = bisect.bisect_left(fund_times[a], t_end)
            else:
                hi = bisect.bisect_right(fund_times[a], t_end)
            fwin[a] = fs[lo:hi]
        step = run_step(bot, t_end, window, fwin, pf, closes, state, "backtest", quote_filled)
        if step.quotes is not None:
            # 気配を出す戦略は持ち高を自分で管理する (下のレバレッジの配分し直しは目標比率の戦略のもの)
            pending_quotes = step.quotes
            continue
        targets = step.targets
        if targets is not None:
            pending, last_targets = targets, targets
            continue
        # 戦略が「現状維持」でも、先物口座のレバレッジが目標から外れたら配分し直す
        for venue in {insts[a].venue for a in pf.holdings if insts[a].is_perp}:
            lev = effective_leverage(pf, insts, closes, venue)
            if lev > bot.leverage * bot.rebalance_band or lev < bot.leverage / bot.rebalance_band:
                pending = last_targets
                res.events.append(Event(t_end, "rebalance", f"{venue} leverage {lev:.2f} -> {bot.leverage:.2f}"))
                break

    res.metrics = compute_metrics(res.equity, res.fills)
    res.final = pf
    return res


def backtest(
    bot: Bot,
    bars: Union[Sequence[Candle], Mapping[str, Sequence[Candle]]],
    funding: Optional[Mapping[str, Sequence[FundingPoint]]] = None,
) -> BacktestResult:
    """同期版。1 銘柄なら足のリストをそのまま渡せる"""
    if not isinstance(bars, Mapping):
        bars = {bot.primary: bars}
    return asyncio.run(backtest_async(bot, bars, funding))
