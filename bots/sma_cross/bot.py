from tbf import Bot, Context, Decision, Risk, spot
from tbf.core import indicators as ind


def strategy(ctx: Context):
    fast = ind.sma(ctx.closes, ctx.params["fast"])
    slow = ind.sma(ctx.closes, ctx.params["slow"])
    if fast is None or slow is None:
        return None
    if fast > slow:
        return Decision(1, f"fast {fast:.2f} > slow {slow:.2f}")
    return Decision(0, f"fast {fast:.2f} <= slow {slow:.2f}")


bot = Bot(
    id="sma_cross",
    description="短期 SMA が長期 SMA を上回っている間ロング",
    instruments={
        # 価格・足は Coinbase から取る。Binance は Cloudflare Workers から安定して取れない
        # (発注先は venue のまま。実測と理由は docs/market-data.md / TRA-81)
        "BTCUSDT": spot("BTCUSDT", price_source=("coinbase", "BTC-USD")),
    },
    timeframe="1h",
    lookback=60,
    capital=1000,
    # 動かさない (2026-12-15 オーナーの指示で deploy から外した)。コードは残す
    deploy=[],
    # 止まるのは 1 日 5% 減のときだけで、24 時間後に自動で再開する。
    # ドローダウンでは止めない (2026-12-15 オーナーの指示で 20% の上限を外した)
    risk=Risk(max_drawdown=None, max_daily_loss=0.05, daily_loss_resume_hours=24.0),
    params={"fast": 10, "slow": 50},
    strategy=strategy,
)
