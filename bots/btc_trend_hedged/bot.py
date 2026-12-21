"""
BTC 無期限先物 (Hyperliquid) の順張り (btc_trend_funding_throttle と同じコア) に、
「この持ち高はリスクに見合っているか」で決めるヘッジ率 h (0〜1) を重ねる。4 時間足。

コア (btc_trend_funding_throttle から写したもの。既定値も同じ):
- 入る: 終値が直前 entry_n 本の高値を上抜けたらロング、安値を下抜けたらショート (Donchian)
- 出る: ロングは終値が直前 exit_n 本の安値を、ショートは高値を抜けたら
- 大きさ: 目標ボラ ÷ 実現ボラ を 0〜max_weight に丸め、自分の向きに過熱したファンディングで絞る
- 今の比率と resize_band 以上ずれたら合わせ直す

ヘッジ:
- 出す比率は コア × (1 - h)。コアと同じ perp でヘッジするので、ヘッジは「正味の持ち高を減らす」のと同じ
  (逆向きの建玉を別に持つわけではない)。h=1 なら持ち高 0 だが、コアの向き (入っているかどうか) は
  ctx.state に覚えておき、コアの出口が来るまでは「入っている」扱いを続ける。
- h は確定足だけから毎足決める (先読みなし)。判定はトレンドの質:
  直近 ER_N 本の効率比 ER = 正味の値動き ÷ 足ごとの値動きの絶対値の合計 を自分の向きで見る。
  ランダムウォークなら |ER| ≒ 1/√ER_N なので、q = ER × 向き × √ER_N を「ランダムウォークの何倍まっすぐか」とみる。
  q >= Q_ZERO で 0、q <= Q_FULL で 1、あいだは直線。自分と逆向きの値動きなら q は 0 とみる (目一杯ヘッジ)。
  h = hedge_max × その値。もみ合い (= 同じリスクで取れるリターンが小さい) ほど h が上がる。
- 「出口までに返す含み益」(出口までの距離 ÷ 実現ボラ) で h を上げる案も試したが、どの強さでも
  年率・シャープ・Calmar が h=0 より悪かったので入れていない (大きく伸びたトレンドほど量を落とすため)。
- 資産曲線 (落ち込み) は見ない。止めるのは日次損失だけ (オーナーの方針)。

hedge_max=0 で btc_trend_funding_throttle と同じ動きになる (比較用)。

足は 4h。Hyperliquid の 4h 足は API の上限 5000 本で約 830 日さかのぼれる (1h だと約 208 日)。
"""

import math

from tbf import Bot, Context, Decision, Risk, perp

BARS_PER_YEAR = 6 * 365  # 4h 足。暗号資産は毎日動く
FUNDING_HOURS = 72  # 過熱を見る窓 (時間)。コアと同じ設計上の固定

# ヘッジの判定の固定値。スイープしない (params に出さない)。
# Q_ZERO / Q_FULL はランダムウォークの理論値 (q ≒ 1) を基準に、成績を見る前に決めた。
# ER_N は最初 60 (exit_n と同じ 10 日) で書いたが h=0 より悪く、20〜180 本を比べたあとで
# 「ブレイクを判定する窓 (entry_n の既定値) と同じ 120 本」に変えた。成績を見てから決めた値である点に注意。
ER_N = 120  # トレンドの質を見る窓 (4h x 120 = 20 日)
Q_ZERO = 1.0  # q がランダムウォーク並み以上ならヘッジしない
Q_FULL = 0.5  # ランダムウォークの半分以下のまっすぐさなら目一杯ヘッジ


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
    """過熱による倍率 (floor〜1)。btc_trend_funding_throttle と同じ"""
    if apr is None or direction == 0:
        return 1.0
    crowd = apr * direction
    if crowd <= lo:
        return 1.0
    if crowd >= hi:
        return floor
    return 1.0 - (1.0 - floor) * (crowd - lo) / (hi - lo)


def _ramp(x: float, zero: float, full: float) -> float:
    """x が zero で 0、full で 1、あいだは直線 (zero > full でも可)"""
    t = (x - zero) / (full - zero)
    return max(0.0, min(1.0, t))


def efficiency_ratio(closes: list, n: int):
    """符号つきの効率比 (正味の値動き ÷ 値動きの絶対値の合計)。-1〜1。足りなければ None"""
    if len(closes) < n + 1:
        return None
    w = closes[-(n + 1) :]
    path = sum(abs(b - a) for a, b in zip(w, w[1:]))
    if path <= 0:
        return 0.0
    return (w[-1] - w[0]) / path


def quality_hedge(closes: list, direction: int) -> float:
    """トレンドの質によるヘッジ率 (0〜1)。もみ合い・逆行ほど大きい"""
    er = efficiency_ratio(closes, ER_N)
    if er is None or direction == 0:
        return 0.0
    q = max(0.0, er * direction) * math.sqrt(ER_N)
    return _ramp(q, Q_ZERO, Q_FULL)


def hedge_ratio(p: dict, closes: list, direction: int) -> float:
    """h (0〜1) = hedge_max × トレンドの質の判定"""
    hmax = max(0.0, min(1.0, float(p["hedge_max"])))
    if hmax == 0 or direction == 0:
        return 0.0
    return hmax * quality_hedge(closes, direction)


def strategy(ctx: Context):
    p = ctx.params
    cs = ctx.candles
    st = ctx.state
    entry_n, exit_n = p["entry_n"], p["exit_n"]
    if len(cs) < max(entry_n, exit_n) + 1:
        return None
    base = base_size(ctx.closes, p["target_vol"], p["vol_window"], p["max_weight"])
    if base is None:
        return None
    last = cs[-1]
    apr = ctx.funding_apr("perp", FUNDING_HOURS)
    qty = ctx.position.qty

    # コアの向き。ヘッジで持ち高が 0 でも、コアが入っている間は向きを覚えておく
    d = int(st.get("dir", 0))
    if qty != 0:
        d = 1 if qty > 0 else -1  # 実際の持ち高が正しい (元の bot と同じく持ち高を優先)
    elif d != 0 and abs(st.get("last_w", 0.0)) >= p["resize_band"]:
        # 出したはずの持ち高が外で消えた (停止の手仕舞い・清算)。元の bot と同じく入り直しを待つ。
        # ヘッジで 0 やごく小さい比率にしていたときは、持ち高 0 でもコアは入ったまま
        d = 0

    def core(direction: int) -> float:
        m = throttle_mult(apr, direction, p["throttle_lo"], p["throttle_hi"], p["throttle_floor"]) if p["throttle"] else 1.0
        return direction * base * m

    def emit(direction: int, w: float, reason: str):
        st["dir"], st["last_w"] = direction, w
        return Decision(w, reason)

    if d != 0:
        prev = cs[-(exit_n + 1) : -1]
        lo, hi = min(c.low for c in prev), max(c.high for c in prev)
        if d > 0 and last.close < lo:
            return emit(0, 0.0, f"exit long: close {last.close:.0f} < {exit_n}-bar low")
        if d < 0 and last.close > hi:
            return emit(0, 0.0, f"exit short: close {last.close:.0f} > {exit_n}-bar high")
        h = hedge_ratio(p, ctx.closes, d)
        w = core(d) * (1 - h)
        st["dir"] = d
        if abs(w - ctx.weight(ctx.primary)) >= p["resize_band"]:
            return emit(d, w, f"resize to {w:+.2f} (hedge {h:.2f}, funding {_fmt(apr)})")
        return None

    st["dir"] = 0
    prev = cs[-(entry_n + 1) : -1]
    for direction, broke in ((1, last.close > max(c.high for c in prev)), (-1, last.close < min(c.low for c in prev))):
        if not broke:
            continue
        h = hedge_ratio(p, ctx.closes, direction)
        w = core(direction) * (1 - h)
        side = "long" if direction > 0 else "short"
        return emit(direction, w, f"enter {side}: {entry_n}-bar break, size {w:+.2f} (hedge {h:.2f}, funding {_fmt(apr)})")
    return None


def _fmt(apr) -> str:
    return "n/a" if apr is None else f"{apr:.1f}%/y"


bot = Bot(
    id="btc_trend_hedged",
    description="BTC 先物の Donchian 順張り (throttle と同じコア)。もみ合い・逆行でトレンドの質が低いときは正味の持ち高を減らす (ヘッジ)",
    instruments={"perp": perp("BTC")},  # Hyperliquid (足・ファンディングとも Hyperliquid から)
    timeframe="4h",
    lookback=200,  # entry_n=120 と vol_window=180 が収まる長さ
    capital=1000,
    leverage=2,
    deploy=["paper"],
    # btc_trend_funding_throttle と同じ: paper では止めない。1 日 10% 減の停止は 24 時間で自動再開 (回数の上限なし)
    risk=Risk(max_drawdown=None, max_daily_loss=0.1, halt_in_paper=False, daily_loss_resume_hours=24),
    params={
        # ---- コア (btc_trend_funding_throttle と同じ既定値) ----
        "entry_n": 120,
        "exit_n": 60,
        "target_vol": 0.2,
        "vol_window": 180,
        "max_weight": 1.0,
        "resize_band": 0.1,
        "throttle": 1,
        "throttle_lo": 20.0,
        "throttle_hi": 50.0,
        "throttle_floor": 0.25,
        # ---- ヘッジ ----
        "hedge_max": 0.5,  # h の上限。0 でコアと同じ動き。0.5 は成績を見る前に置いた値
    },
    strategy=strategy,
)
