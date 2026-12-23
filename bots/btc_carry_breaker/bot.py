"""
BTC 現物ロング + 無期限先物ショートのデルタニュートラルキャリー。
ファンディング回路遮断器つき。

遮断器は取引ルールではなく歯止めである。閾値は採用基準 §1-4-1 の固定仕様で、
スイープ対象にしてはいけない (結果を見てから閾値を選べるなら歯止めではなくなる)。
既定状態は「閉」= 取引可。ファンディング履歴が足りず平均が計算できない間は
「事故の証拠がない」とみなして通常どおり建てる。
"""

from tbf import Bot, Context, Decision, Risk, perp, spot

# 採用基準 §1-4-1 の固定値。変更には人間の承認が必要。
WINDOW_HOURS = 72  # 観測窓: 直近 72 時間の平均ファンディング (年率%)
BREAK_APR = -25.0  # 遮断 (開): これを下回ったら全銘柄を手仕舞う
RESTORE_APR = -10.0  # 復帰 (閉): ここまで回復したら建て直す (ヒステリシス 15pt)


def strategy(ctx: Context):
    apr = ctx.funding_apr("perp", WINDOW_HOURS)
    tripped = bool(ctx.state.get("breaker_open"))
    if apr is not None:
        if not tripped and apr < BREAK_APR:
            tripped = True
            ctx.state["breaker_trips"] = ctx.state.get("breaker_trips", 0) + 1
        elif tripped and apr >= RESTORE_APR:
            tripped = False
            ctx.state["breaker_restores"] = ctx.state.get("breaker_restores", 0) + 1
    ctx.state["breaker_open"] = tripped

    held = ctx.holding("spot").qty != 0 or ctx.holding("perp").qty != 0
    if tripped:
        if not held:
            return None
        return Decision(weights={}, reason=f"breaker open: funding {apr:.1f}%/y")
    if not held:
        w = ctx.neutral_weight()  # 現物代金 + 先物証拠金で資金を使い切る比率
        return Decision(weights={"spot": w, "perp": -w}, reason="carry on")
    return None


bot = Bot(
    id="btc_carry_breaker",
    description="BTC キャリー (現物ロング + 先物ショート) + ファンディング回路遮断器",
    instruments={
        # 現物レッグは国内の登録業者 (GMOコイン)。bitbank のコストも DEFAULT_FEES に入っていて
        # instruments.spot.venue=bitbank で差し替えられる。どちらにするかは実弾の段で決める
        # (TRA-50 §1-6 では年率 0.03pt しか違わない)。
        # 価格・足は Coinbase の USD 建てで代用する近似 (国内業者の板は JPY 建てで取り込んでいない)。
        # ずれの実測は tbf/core/instrument.py の Instrument.price_source のコメントを参照。
        "spot": spot("BTCUSDT", venue="gmo", price_source=("coinbase", "BTC-USD"),
                     order_type="limit", unfilled="market"),
        "perp": perp("BTC"),
    },
    timeframe="1h",
    lookback=1,
    capital=10_000,
    leverage=3,
    # 2026-12-15 に deploy から外したが、2026-12-24 オーナーの指示で paper に戻した
    deploy=["paper"],
    # ドローダウンでは止めない (2026-12-15 オーナーの指示で 10% の上限を外した)。
    # 日次損失の上限も無いので、損失で bot が止まることは無い (残るのは上のファンディング遮断器だけ)
    risk=Risk(max_drawdown=None),
    strategy=strategy,
)
