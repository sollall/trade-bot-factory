from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from tbf.core.bot import Bot, Context, Quote, Targets, normalize_quotes, normalize_targets
from tbf.core.portfolio import Portfolio, equity, weights
from tbf.core.types import Candle, Fill, FundingPoint, Mode


@dataclass(frozen=True)
class Step:
    """戦略 1 回分の結果。targets (目標比率) と quotes (気配) はどちらか一方だけが入る"""

    targets: Optional[Targets] = None
    reason: Optional[str] = None
    # None = 気配を出さない戦略。dict (空でも) = 次の足のあいだ置く気配
    quotes: Optional[dict[str, Quote]] = None


def run_step(
    bot: Bot,
    time: int,
    bars: Mapping[str, list[Candle]],
    funding: Mapping[str, list[FundingPoint]],
    pf: Portfolio,
    prices: Mapping[str, float],
    state: dict[str, Any],
    mode: Mode,
    fills: Sequence[Fill] = (),
    signals: Sequence[Mapping[str, Any]] = (),
) -> Step:
    """バックテスト・ペーパー・本番で共通の意思決定。state は戦略が書き換えうる。
    fills は前回の実行のあとに約定した気配 (戦略が在庫の数え方を合わせるのに使う)"""
    ctx = Context(
        time=time,
        bars={a: list(bars.get(a, []))[-bot.lookback :] for a in bot.instruments},
        funding_history={a: list(funding.get(a, [])) for a in bot.instruments if bot.instruments[a].is_perp},
        holdings={a: p for a, p in pf.holdings.items()},
        weights=weights(pf, bot.instruments, prices),
        cash=pf.total_cash,
        equity=equity(pf, bot.instruments, prices),
        params=bot.params,
        state=state,
        mode=mode,
        instruments=dict(bot.instruments),
        primary=bot.primary,
        leverage=bot.leverage,
        fills=list(fills),
        prices=dict(prices),
        signals=[dict(s) for s in signals],
    )
    result = bot.strategy(ctx)
    targets, reason = normalize_targets(bot, result)
    return Step(targets, reason, normalize_quotes(bot, result))


def run_strategy(
    bot: Bot,
    time: int,
    bars: Mapping[str, list[Candle]],
    funding: Mapping[str, list[FundingPoint]],
    pf: Portfolio,
    prices: Mapping[str, float],
    state: dict[str, Any],
    mode: Mode,
) -> tuple[Optional[Targets], Optional[str]]:
    """目標比率だけを返す従来の形 (気配は見ない)"""
    step = run_step(bot, time, bars, funding, pf, prices, state, mode)
    return step.targets, step.reason


def utc_day(time_ms: int) -> str:
    return datetime.fromtimestamp(time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
