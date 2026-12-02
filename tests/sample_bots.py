"""
テスト用の見本 bot (bots/ には置かない = デプロイされない)。
現物ロング + 先物ショートのファンディング裁定。複数銘柄・ファンディング・--sweep / --walk-forward の検証に使う。
"""

from tbf import Bot, Context, Decision, Risk, perp, spot

INSTRUMENTS = {
    "spot": spot("ETHUSDT", price_source=("coinbase", "ETH-USD")),
    "perp": perp("ETH"),
}


def carry_strategy(ctx: Context):
    """直近の平均ファンディング (年率) が entry_apr% 以上で建て、exit_apr% 以下で解消する"""
    p = ctx.params
    apr = ctx.funding_apr("perp", p["lookback_hours"])
    if apr is None:
        return None
    in_position = ctx.holding("perp").qty != 0
    if not in_position and apr >= p["entry_apr"]:
        ctx.state["entered_at"] = ctx.time
        w = ctx.neutral_weight()
        return Decision(weights={"spot": w, "perp": -w}, reason=f"funding {apr:.1f}%/y")
    held_hours = (ctx.time - ctx.state.get("entered_at", ctx.time)) / 3_600_000
    if in_position and apr <= p["exit_apr"] and held_hours >= p["min_hold_hours"]:
        return Decision(weights={}, reason=f"funding {apr:.1f}%/y")
    return None


def hedged_strategy(ctx: Context):
    """比較用: ヘッジしたまま持ちっぱなし"""
    if ctx.holding("perp").qty == 0:
        w = ctx.neutral_weight()
        return {"spot": w, "perp": -w}
    return None


carry = Bot(
    id="sample_carry",
    instruments=INSTRUMENTS,
    timeframe="1h",
    lookback=24,
    capital=10_000,
    leverage=3,
    risk=Risk(max_drawdown=0.1),
    params={"lookback_hours": 24, "entry_apr": 10.0, "exit_apr": 2.0, "min_hold_hours": 24},
    strategy=carry_strategy,
)

hedged = Bot(
    id="sample_hedged",
    instruments=INSTRUMENTS,
    timeframe="1h",
    lookback=1,
    capital=10_000,
    leverage=3,
    risk=Risk(max_drawdown=0.1),
    strategy=hedged_strategy,
)
