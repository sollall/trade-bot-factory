"""btc_trend_hedged: throttle と同じ Donchian 順張りのコア × (1 - h)。h はトレンドの質 (効率比) で決める"""

from dataclasses import replace
import importlib
import math
import random

from tbf.backtest.engine import backtest
from tbf.core.bot import Context
from tbf.core.types import HOUR, Candle, FundingPoint, Position
from tbf.registry import load_bot

BOT_ID = "btc_trend_hedged"
CORE_ID = "btc_trend_funding_throttle"
BAR = 4 * HOUR
T0 = 1_767_225_600_000  # 2026-01-01
mod = importlib.import_module(f"bots.{BOT_ID}.bot")
# ヘッジの判定の固定値。スイープしない (params に出さない)。変えるならこのテストも意図して変える
SPEC = {"ER_N": 120, "Q_ZERO": 1.0, "Q_FULL": 0.5}


def bars(closes):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Candle(T0 + i * BAR, prev, max(prev, c), min(prev, c), c))
        prev = c
    return out


def funding_at(apr: float, n_bars: int):
    rate = apr / 100 / (24 * 365)
    return [FundingPoint(T0 + h * HOUR, rate, 0.0) for h in range(n_bars * 4 + 4)]


def noisy_path(seed: int, n: int, drift: float = 0.0, vol: float = 0.01):
    rng = random.Random(seed)
    px, out = 100.0, []
    for _ in range(n):
        px *= math.exp(drift + rng.gauss(0, vol))
        out.append(px)
    return out


def run(bot_id, closes, apr=10.0, **params):
    bot = load_bot(bot_id)
    if params:
        bot = bot.with_params(**params)
    cs = bars(closes)
    return backtest(bot, {"perp": cs}, {"perp": funding_at(apr, len(cs))})


def test_bot_is_paper_only_and_core_matches_throttle_bot():
    bot, core = load_bot(BOT_ID), load_bot(CORE_ID)
    assert bot.deploy == ("paper",)
    inst = bot.instruments[bot.primary]
    assert inst.kind == "perp" and inst.venue == "hyperliquid" and inst.symbol == "BTC"
    assert bot.timeframe == core.timeframe == "4h"
    # コアの既定値・リスク設定は throttle bot と同じ (比較のため)
    assert {k: v for k, v in bot.params.items() if not k.startswith("hedge_")} == core.params
    assert set(bot.params) - set(core.params) == {"hedge_max"}
    # 再開回数の上限は使わない (2026-12-15 の方針)。このブランチの throttle bot にはまだ残っているので外して比べる
    assert bot.risk.daily_loss_max_resumes is None
    assert bot.risk == replace(core.risk, daily_loss_max_resumes=None)
    assert bot.leverage == core.leverage and bot.lookback == core.lookback
    assert bot.risk.max_drawdown is None  # 資産曲線では止めない (日次損失だけ)
    assert 0 < bot.params["hedge_max"] <= 1
    assert bot.lookback > mod.ER_N


def test_hedge_thresholds_are_fixed_values_not_params():
    assert {k: getattr(mod, k) for k in SPEC} == SPEC
    keys = {k.lower() for k in load_bot(BOT_ID).params}
    assert not keys & {k.lower() for k in SPEC} and not any(k.startswith(("q_", "er_")) for k in keys)


def test_quality_hedge_straight_trend_is_zero_chop_and_counter_trend_are_full():
    n = mod.ER_N
    up = [100.0 + i for i in range(n + 1)]
    assert mod.quality_hedge(up, 1) == 0.0  # まっすぐ自分の向き -> ヘッジしない
    assert mod.quality_hedge(up, -1) == 1.0  # 逆向きにまっすぐ -> 目一杯
    chop = [100.0 + (i % 2) for i in range(n + 1)]
    assert mod.quality_hedge(chop, 1) == 1.0 and mod.quality_hedge(chop, -1) == 1.0
    assert mod.quality_hedge(up[:n], 1) == 0.0  # 足りなければヘッジしない
    # q = ER * sqrt(N) が Q_ZERO と Q_FULL のあいだなら直線
    q_mid = (mod.Q_ZERO + mod.Q_FULL) / 2
    assert abs(mod._ramp(q_mid, mod.Q_ZERO, mod.Q_FULL) - 0.5) < 1e-12


def test_hedge_ratio_is_scaled_by_hedge_max_and_off_at_zero():
    chop = [100.0 + (i % 2) for i in range(mod.ER_N + 1)]
    assert mod.hedge_ratio({"hedge_max": 0.5}, chop, 1) == 0.5
    assert mod.hedge_ratio({"hedge_max": 0.0}, chop, 1) == 0.0
    assert mod.hedge_ratio({"hedge_max": 1.0}, chop, 0) == 0.0


def test_hedge_max_zero_trades_exactly_like_the_throttle_bot():
    closes = noisy_path(1, 900, vol=0.02)
    a = run(BOT_ID, closes, hedge_max=0.0)
    b = run(CORE_ID, closes)
    assert len(b.fills) > 4  # 売買が起きる系列であること
    assert [(f.time, f.side, round(f.qty, 12)) for f in a.fills] == [(f.time, f.side, round(f.qty, 12)) for f in b.fills]
    assert abs(a.metrics.end_equity - b.metrics.end_equity) < 1e-9


def test_choppy_breakout_is_entered_smaller_and_in_the_same_direction():
    # もみ合いのあとの上抜け: 直近 ER_N 本の効率比は低いので h > 0
    flat = [100.0 + 0.5 * (i % 2) for i in range(220)]
    cs = flat + [101.5, 102.0]
    hedged = [f for f in run(BOT_ID, cs, hedge_max=0.5).fills if not f.reduce]
    plain = [f for f in run(BOT_ID, cs, hedge_max=0.0).fills if not f.reduce]
    assert hedged and plain and hedged[0].side == plain[0].side == "buy"  # 向きは変えない
    assert hedged[0].qty < plain[0].qty


def ctx_for(closes, qty=0.0, weight=0.0, state=None, **params):
    bot = load_bot(BOT_ID)
    cs = bars(closes)[-bot.lookback :]
    return Context(
        time=cs[-1].time + BAR,
        bars={"perp": cs},
        funding_history={"perp": []},
        holdings={"perp": Position(qty)} if qty else {},
        weights={"perp": weight} if weight else {},
        cash=bot.capital,
        equity=bot.capital,
        params={**bot.params, **params},
        state=state if state is not None else {},
        mode="paper",
        instruments=dict(bot.instruments),
        primary=bot.primary,
        leverage=bot.leverage,
    )


# 上抜けのあと、出口 (exit_n 本の安値) を割らずに ER_N 本以上もみ合った系列
CHOP_AFTER_BREAK = [100.0 + 0.5 * (i % 2) for i in range(80)] + [104.0 + 0.4 * (i % 2) for i in range(mod.ER_N + 2)]


def test_full_hedge_keeps_the_core_long_while_flat():
    st = {"dir": 1, "last_w": 0.5}
    d = mod.strategy(ctx_for(CHOP_AFTER_BREAK, qty=1.0, weight=0.5, state=st, hedge_max=1.0))
    assert d is not None and d.target_exposure == 0.0  # もみ合いで h=1 -> 持ち高 0
    assert st["dir"] == 1 and st["last_w"] == 0.0  # コアはロングのまま
    # 次の足: 持ち高 0 でもコアはロング (入り直しも、ショートもしない)
    assert mod.strategy(ctx_for(CHOP_AFTER_BREAK, state=st, hedge_max=1.0)) is None
    assert st["dir"] == 1
    # ヘッジ無しなら同じ足でコアのロングを保つ大きさ (> 0) に戻す
    d = mod.strategy(ctx_for(CHOP_AFTER_BREAK, state=st, hedge_max=0.0))
    assert d is not None and d.target_exposure > 0 and st["dir"] == 1


def test_position_closed_outside_resets_the_core_like_the_throttle_bot():
    # 出したはずのロング (last_w >= resize_band) が無い = 停止の手仕舞いや清算。コアも抜けて上抜けを待つ
    st = {"dir": 1, "last_w": 0.5}
    assert mod.strategy(ctx_for(CHOP_AFTER_BREAK, state=st, hedge_max=0.0)) is None
    assert st["dir"] == 0


def test_core_exit_still_fires_while_fully_hedged():
    st = {"dir": 1, "last_w": 0.0}
    down = CHOP_AFTER_BREAK + [100.0]  # exit_n 本の安値 (104.0) を割る
    d = mod.strategy(ctx_for(down, state=st, hedge_max=1.0))
    assert d is not None and d.target_exposure == 0.0 and st["dir"] == 0


def test_no_lookahead_fills_do_not_depend_on_future_bars():
    closes = noisy_path(7, 800, vol=0.02)
    full = run(BOT_ID, closes)
    cut = 600
    part = run(BOT_ID, closes[:cut])
    t_end = T0 + cut * BAR
    key = lambda fs: [(f.time, f.side, round(f.qty, 12)) for f in fs if f.time < t_end]  # noqa: E731
    assert key(part.fills) == key(full.fills)
