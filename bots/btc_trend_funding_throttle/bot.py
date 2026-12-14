"""
BTC 無期限先物 (Hyperliquid) の順張り (ロング / ショート) + ボラティリティ目標 + ファンディングで量を絞る。4 時間足。

- 入る: 終値が「直前 entry_n 本の高値」を上抜けたらロング、「直前 entry_n 本の安値」を下抜けたらショート (Donchian)
- 出る: ロングは終値が「直前 exit_n 本の安値」を下抜けたら、ショートは「直前 exit_n 本の高値」を上抜けたら (exit_n < entry_n)
- 大きさ: 目標ボラ ÷ 実現ボラ (直近 vol_window 本の 4h 対数リターンの標準偏差を年率にしたもの) を 0〜max_weight に丸める
- 過熱で絞る: 直近 FUNDING_HOURS 時間の平均ファンディング (年率 %) を「自分の向き」で見る
  (ロングなら そのまま、ショートなら 符号を反転)。それが throttle_lo 以下なら 1 倍、throttle_hi 以上なら
  throttle_floor 倍、あいだは直線で。向きは変えない (量を減らすだけ)。ファンディングが取れないときは 1 倍。
- 持っている間も、今の比率と resize_band 以上ずれたら合わせ直す (毎足の細かい売買はしない)

throttle=0 で絞りを切ると、同じ順張りの素の版になる (比較用)。

足は 4h。Hyperliquid の 4h 足は API の上限 5000 本で約 830 日さかのぼれる (1h だと約 208 日)。
"""

import math

from tbf import Bot, Context, Decision, Risk, perp

BARS_PER_YEAR = 6 * 365  # 4h 足。暗号資産は毎日動く
FUNDING_HOURS = 72  # 過熱を見る窓 (時間)。設計上の固定 (スイープしない)


def realized_vol(closes: list, window: int):
    """直近 window 本の対数リターンの標準偏差 (年率)。足りなければ None"""
    if len(closes) < window + 1:
        return None
    w = closes[-(window + 1) :]
    rets = [math.log(b / a) for a, b in zip(w, w[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var * BARS_PER_YEAR)


def base_size(closes: list, target_vol: float, window: int, cap: float):
    vol = realized_vol(closes, window)
    if vol is None:
        return None
    if vol <= 0:
        return cap
    return max(0.0, min(cap, target_vol / vol))


def throttle_mult(apr, direction: int, lo: float, hi: float, floor: float) -> float:
    """
    過熱による倍率 (floor〜1)。apr は年率 % のファンディング、direction は +1 (ロング) / -1 (ショート)。
    ロングはファンディングが高いほど、ショートは低い (マイナスに大きい) ほど絞る。
    """
    if apr is None or direction == 0:
        return 1.0
    crowd = apr * direction  # 自分の向きに払っている側のファンディング
    if crowd <= lo:
        return 1.0
    if crowd >= hi:
        return floor
    return 1.0 - (1.0 - floor) * (crowd - lo) / (hi - lo)


def strategy(ctx: Context):
    p = ctx.params
    cs = ctx.candles
    entry_n, exit_n = p["entry_n"], p["exit_n"]
    if len(cs) < max(entry_n, exit_n) + 1:
        return None
    base = base_size(ctx.closes, p["target_vol"], p["vol_window"], p["max_weight"])
    if base is None:
        return None
    last = cs[-1]
    apr = ctx.funding_apr("perp", FUNDING_HOURS)

    def sized(direction: int) -> float:
        m = throttle_mult(apr, direction, p["throttle_lo"], p["throttle_hi"], p["throttle_floor"]) if p["throttle"] else 1.0
        return direction * base * m

    qty = ctx.position.qty
    if qty != 0:
        d = 1 if qty > 0 else -1
        prev = cs[-(exit_n + 1) : -1]
        if d > 0 and last.close < min(c.low for c in prev):
            return Decision(0, f"exit long: close {last.close:.0f} < {exit_n}-bar low")
        if d < 0 and last.close > max(c.high for c in prev):
            return Decision(0, f"exit short: close {last.close:.0f} > {exit_n}-bar high")
        w = sized(d)
        if abs(w - ctx.weight(ctx.primary)) >= p["resize_band"]:
            return Decision(w, f"resize to {w:+.2f} (funding {_fmt(apr)})")
        return None

    prev = cs[-(entry_n + 1) : -1]
    if last.close > max(c.high for c in prev):
        w = sized(1)
        return Decision(w, f"enter long: {entry_n}-bar high break, size {w:+.2f} (funding {_fmt(apr)})")
    if last.close < min(c.low for c in prev):
        w = sized(-1)
        return Decision(w, f"enter short: {entry_n}-bar low break, size {w:+.2f} (funding {_fmt(apr)})")
    return None


def _fmt(apr) -> str:
    return "n/a" if apr is None else f"{apr:.1f}%/y"


bot = Bot(
    id="btc_trend_funding_throttle",
    description="BTC 先物の高値・安値抜け (Donchian) 順張り。ファンディングが自分の向きに過熱していたら量を絞る",
    instruments={"perp": perp("BTC")},  # Hyperliquid (足・ファンディングとも Hyperliquid から)
    timeframe="4h",
    lookback=200,  # entry_n=120 と vol_window=180 が収まる長さ
    capital=1000,
    leverage=2,  # 比率は max_weight=1 まで。証拠金は想定元本の半分
    deploy=["paper"],
    # paper では止めずに回し続ける (live だけ止める)。1 日 10% 減の停止は 24 時間で自動再開、ただし 3 回まで。
    # 4 回目の 10% 減の停止は人間が再開する。
    # ドローダウンでは止めない (2026-12-15 オーナーの指示で 25% の上限を外した)
    risk=Risk(
        max_drawdown=None, max_daily_loss=0.1, halt_in_paper=False, daily_loss_resume_hours=24, daily_loss_max_resumes=3
    ),
    params={
        "entry_n": 120,  # 20 日 (4h x 120)
        "exit_n": 60,  # 10 日
        "target_vol": 0.2,  # btc_vol_breakout と同じ
        "vol_window": 180,  # 30 日
        "max_weight": 1.0,
        "resize_band": 0.1,
        # 過熱の絞り。閾値はファンディングの分布だけを見て先に決めた (成績を見て選んでいない):
        # BTC の 72h 平均は中央値 約 10%/y (Hyperliquid の基準 0.01%/8h ≒ 11%/y)、上位 10% が約 20%/y、上位 5% が約 30%/y
        "throttle": 1,  # 0 で絞りなし (比較用)
        "throttle_lo": 20.0,  # これ以下は 1 倍
        "throttle_hi": 50.0,  # これ以上は throttle_floor 倍
        "throttle_floor": 0.25,
    },
    strategy=strategy,
)
