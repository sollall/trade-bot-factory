"""
btc_vol_breakout に「過熱フィルタ」を足した版。

高値抜けで入る条件は元と同じ。ただし直近 fr_window_h 時間の BTC 無期限先物 (Hyperliquid) の
平均ファンディングが年率 fr_max_apr % を超えている (= ロングが混んでいる) ときは新規に入らない。
手仕舞い・持ち高の合わせ直しは元と同じで、フィルタは見ない。
ファンディングが取れない間は元と同じく入る。

先物 (perp) はファンディングを読むためだけに持っている。比率は常に 0 で、建てることはない。
"""

import math

from tbf import Bot, Context, Decision, Risk, perp, spot

# 以下 2 つは btc_vol_breakout と同じ (bot が import してよいのは標準ライブラリと tbf だけなので写し)
DAYS_PER_YEAR = 365  # 暗号資産は毎日動く


def realized_vol(closes: list, window: int):
    """直近 window 本の日次対数リターンの標準偏差 (年率)。足りなければ None"""
    if len(closes) < window + 1:
        return None
    w = closes[-(window + 1) :]
    rets = [math.log(b / a) for a, b in zip(w, w[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var * DAYS_PER_YEAR)


def target_size(closes: list, target_vol: float, window: int):
    vol = realized_vol(closes, window)
    if vol is None:
        return None
    if vol <= 0:
        return 1.0
    return max(0.0, min(1.0, target_vol / vol))


def strategy(ctx: Context):
    p = ctx.params
    cs = ctx.candles
    entry_n, exit_n = p["entry_n"], p["exit_n"]
    if len(cs) < max(entry_n, exit_n) + 1:
        return None
    last = cs[-1]
    size = target_size(ctx.closes, p["target_vol"], p["vol_window"])
    if size is None:
        return None

    if ctx.position.qty > 0:
        floor = min(c.low for c in cs[-(exit_n + 1) : -1])
        if last.close < floor:
            return Decision(0, f"exit: close {last.close:.0f} < {exit_n}-bar low {floor:.0f}")
        if abs(size - ctx.weight(ctx.primary)) >= p["resize_band"]:
            return Decision(size, f"resize to {size:.2f}")
        return None

    ceiling = max(c.high for c in cs[-(entry_n + 1) : -1])
    if last.close > ceiling:
        apr = ctx.funding_apr("perp", p["fr_window_h"])
        if apr is not None and apr > p["fr_max_apr"]:
            ctx.state["skipped_hot"] = ctx.state.get("skipped_hot", 0) + 1
            return None
        return Decision(size, f"enter: close {last.close:.0f} > {entry_n}-bar high {ceiling:.0f}, size {size:.2f}")
    return None


bot = Bot(
    id="btc_vol_breakout_fr",
    description="btc_vol_breakout + 過熱フィルタ (BTC ファンディングが高いときは新規に入らない)",
    instruments={
        "BTCUSDT": spot("BTCUSDT", price_source=("coinbase", "BTC-USD")),
        "perp": perp("BTC"),  # ファンディングを読むだけ。建てない
    },
    timeframe="1d",
    lookback=64,
    capital=1000,
    deploy=["paper"],
    risk=Risk(max_drawdown=0.25, max_daily_loss=0.1),
    params={
        "entry_n": 20, "exit_n": 10, "target_vol": 0.2, "vol_window": 30, "resize_band": 0.1,
        "fr_window_h": 72, "fr_max_apr": 20.0,
    },
    strategy=strategy,
)
