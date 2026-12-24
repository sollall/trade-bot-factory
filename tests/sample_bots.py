"""
テスト用の見本 bot (bots/ には置かない = デプロイされない)。
- carry / hedged: 現物ロング + 先物ショートのファンディング裁定。複数銘柄・ファンディング・--sweep / --walk-forward の検証に使う
- domestic_carry: hedged の現物を国内業者 (GMOコイン) の指値にしたもの。国内業者のコストと価格の取得元の検証に使う
- sma: 現物 1 銘柄 (価格は Coinbase)。価格の取得元のチェックの検証に使う
"""

from tbf import Bot, Context, Decision, Risk, perp, spot
from tbf.core import indicators as ind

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

domestic_carry = hedged.with_settings(
    id="sample_domestic_carry",
    instruments={
        "spot": spot("BTCUSDT", venue="gmo", price_source=("coinbase", "BTC-USD"), order_type="limit", unfilled="market"),
        "perp": perp("BTC"),
    },
)


def sma_strategy(ctx: Context):
    """短期 SMA が長期 SMA を上回っている間ロング"""
    fast, slow = (ind.sma(ctx.closes, ctx.params[k]) for k in ("fast", "slow"))
    if fast is None or slow is None:
        return None
    return 1 if fast > slow else 0


sma = Bot(
    id="sample_sma",
    instruments={"BTCUSDT": spot("BTCUSDT", price_source=("coinbase", "BTC-USD"))},
    timeframe="1h",
    lookback=60,
    capital=1000,
    risk=Risk(max_drawdown=None),
    params={"fast": 10, "slow": 50},
    strategy=sma_strategy,
)
