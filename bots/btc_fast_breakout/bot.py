"""
BTC 無期限先物 (Hyperliquid) の短期ブレイクアウト。高頻度 bot (5 秒ごとに呼ばれる)。

1 分足で「どこを抜けたら入るか」を決め、いまの値段 (5 秒ごと) で出入りと損切りをする。足の確定は待たない。

- 入り: いまの値段が「直近 entry_n 本の確定 1 分足の高値 + break_k × ATR」を上抜けたらロング、
  「安値 - break_k × ATR」を下抜けたらショート。ATR は直近 atr_n 本の 1 分足の平均の値幅 (true range)
- 損切り: 入った値段から stop_k × ATR 逆に動いたら手仕舞い
- トレーリング: 有利に動いたら、損切りの線を「いまの値段 - trail_k × ATR」まで引き上げる (ショートは逆)。
  線は trail_step_k × ATR 以上動かせるときだけ動かす (ctx.state を毎回書き換えないため。下の「state」)
- 時間切れ: max_hold_min 分持ったら手仕舞い
- 売買を抑える:
    - 手仕舞いのあと cooldown_min 分は入らない
    - 1 日 (UTC) に入るのは max_entries_per_day 回まで
    - ATR が値段の min_atr_bps 未満 (動きが小さすぎて、損切りの幅が手数料に近い) なら入らない
- 大きさ: 資産の size 倍 (1 倍未満)。レバレッジは掛けない

損切りの幅 (ATR の何倍か) は入ったときの ATR で決めて、持っている間は変えない。

【state】 ctx.state は中身が変わった回だけ DB に書かれる。書き換えるのは
入るとき / 損切りの線を動かすとき (trail_step_k × ATR ごと) / 手仕舞うとき だけ。
  side: +1 ロング / -1 ショート、stop: 損切りの線、trail: トレーリングの幅、step: 線を動かす最小の幅、
  t: 入った時刻 (ms)、cool: この時刻 (ms) までは入らない、day / n: その日 (UTC) に入った回数

【バックテストとの違い】 バックテストは 1 分足 1 本に 1 回だけ呼ばれ、ctx.price はその足の終値。
つまり「足の終値で判定し、次の足の始値で約定」した場合の数字で、足の中の動き (ひげ) は見ていない。
本番 (paper) は 5 秒ごとの値段で判定し、その場で約定する。なので本番のほうが、
  - ひげで線を抜けただけでも入る・損切りに掛かる (売買回数は増える。だましも増える)
  - 抜けた直後の値段で約定する (終値まで待たないぶん、入りも損切りも線に近い値段になる)

【位置づけ】 高頻度の仕組みを paper で回して確かめるための bot。パラメータは選んでいない
(Hyperliquid の 1 分足は約 3.5 日ぶんしか取れず、選べるだけの期間が無い)。素朴な値を置いてある。
2026-12-02 の一次評価 (約 3.5 日) では、手数料とスリッページを引くと負けている。儲かる根拠は無い。
"""

from tbf import Bot, Context, Decision, Fees, Risk, perp
from tbf.core.step import utc_day

MINUTE = 60_000

# Hyperliquid の基本ティア: テイカー 4.5bps。成行だけ使う。スリッページは片道 2bps と置く
# (往復で (4.5 + 2) × 2 = 13bps)。BTC の板は厚いので実際はこれより小さいはずだが、paper で確かめる
FEES = Fees(taker_rate=0.00045, slippage_bps=2.0)
# 維持証拠金率 = 最大レバレッジ (BTC 40 倍) の逆数の半分。bots/x2_multicoin と同じ値
MAINTENANCE = 0.0125


def atr(candles: list, n: int):
    """直近 n 本の true range の平均。足りなければ None"""
    if n < 1 or len(candles) < n + 1:
        return None
    w = candles[-(n + 1) :]
    trs = [max(c.high - c.low, abs(c.high - prev.close), abs(c.low - prev.close)) for prev, c in zip(w, w[1:])]
    return sum(trs) / n


def closed_before(candles: list, now: int) -> list:
    """now より前に確定した足だけ。

    ちょうど now に確定した足は「いまの値段」の側に入れる (バックテストでは ctx.price がその足の終値なので、
    その足を高値・安値の側に入れると絶対に抜けない。本番では分の変わり目の 1 回だけがこれに当たる)。
    """
    if len(candles) < 2:
        return []
    tf = candles[-1].time - candles[-2].time
    return [c for c in candles if c.time + tf < now]


def channel(candles: list, n: int):
    """直近 n 本の (高値, 安値)。足りなければ None"""
    if n < 1 or len(candles) < n:
        return None
    w = candles[-n:]
    return max(c.high for c in w), min(c.low for c in w)


def is_stale(candles: list, now: int) -> bool:
    """足が古い (取り直しに失敗し続けている)。古い高値・安値では入らない"""
    if len(candles) < 2:
        return True
    tf = candles[-1].time - candles[-2].time
    return now - (candles[-1].time + tf) > 3 * tf


def leave(ctx: Context, reason: str) -> Decision:
    """手仕舞いを返し、クールダウンを始める (state を書くのはこの 1 回)"""
    s = ctx.state
    for k in ("side", "stop", "trail", "step", "t"):
        s.pop(k, None)
    s["cool"] = ctx.time + int(ctx.params["cooldown_min"] * MINUTE)
    return Decision(0.0, reason)


def manage(ctx: Context, px: float):
    """持っている間: 損切り・トレーリング・時間切れ"""
    s, p = ctx.state, ctx.params
    qty = ctx.position.qty
    side = 1 if qty > 0 else -1

    if s.get("side") != side:
        if "side" not in s and ctx.time < s.get("cool", 0):
            # 手仕舞いを出したのに持ち高が残っている (発注が通らなかった)。state は触らず出し直す
            return Decision(0.0, "exit: retry")
        # 持ち高はあるのに記録が無い / 向きが違う (state が消えた等)。いまの値段から損切りを置き直す
        a = atr(ctx.candles, p["atr_n"])
        if a is None or a <= 0:
            return leave(ctx, "exit: no stop on record")
        s.update(side=side, stop=px - side * p["stop_k"] * a, trail=p["trail_k"] * a, step=p["trail_step_k"] * a, t=ctx.time)
        return None

    if (px - s["stop"]) * side <= 0:
        return leave(ctx, f"exit: stop {s['stop']:.1f} (px {px:.1f})")
    if ctx.time - s["t"] >= p["max_hold_min"] * MINUTE:
        return leave(ctx, f"exit: held {p['max_hold_min']} min")

    # トレーリング: step 以上動かせるときだけ線を動かす (= state を書く)
    new_stop = px - side * s["trail"]
    if (new_stop - s["stop"]) * side >= s["step"]:
        s["stop"] = new_stop
    return None


def strategy(ctx: Context):
    px = ctx.price
    if px is None or px <= 0:
        return None
    s, p = ctx.state, ctx.params

    if ctx.position.qty != 0:
        return manage(ctx, px)

    if "side" in s:
        # 記録では持っているのに持ち高が無い (リスク停止の手仕舞い・清算・発注が通らなかった)。クールダウンに入る
        leave(ctx, "")
        return None
    if ctx.time < s.get("cool", 0):
        return None
    if is_stale(ctx.candles, ctx.time):
        return None

    a = atr(ctx.candles, p["atr_n"])
    ch = channel(closed_before(ctx.candles, ctx.time), p["entry_n"])
    if a is None or ch is None or a < px * p["min_atr_bps"] / 10_000:
        return None
    hi, lo = ch
    if px > hi + p["break_k"] * a:
        side = 1
    elif px < lo - p["break_k"] * a:
        side = -1
    else:
        return None

    day = utc_day(ctx.time)
    n = s.get("n", 0) if s.get("day") == day else 0
    if n >= p["max_entries_per_day"]:
        return None

    s.update(
        side=side,
        stop=px - side * p["stop_k"] * a,
        trail=p["trail_k"] * a,
        step=p["trail_step_k"] * a,
        t=ctx.time,
        day=day,
        n=n + 1,
    )
    level = hi if side > 0 else lo
    return Decision(side * p["size"], f"enter {'long' if side > 0 else 'short'}: px {px:.1f} vs {level:.1f} (atr {a:.1f})")


bot = Bot(
    id="btc_fast_breakout",
    description="BTC 先物の短期ブレイクアウト (高頻度)。1 分足の高値・安値を、いまの値段が抜けたら入り、秒単位で損切り・トレーリング",
    instruments={"main": perp("BTC", fees=FEES, maintenance_margin=MAINTENANCE)},
    interval=5,  # 秒。Hyperliquid の allMids を 5 秒に 1 回
    timeframe="1m",
    lookback=90,  # entry_n / atr_n (60) + 余裕
    capital=1000,
    # まずは paper だけ (高頻度の仕組みを実際に回して確かめる)
    # 動かさない (2026-12-15 オーナーの指示で deploy から外した)。コードは残す
    deploy=[],
    # レバレッジは掛けない (証拠金 = 想定元本)。持ち高は資産の size 倍で一定なので、band は広く取って
    # バックテストの「レバレッジの配分し直し」が動かないようにする (0.5 倍は 1 ÷ 3 〜 1 × 3 の中)
    leverage=1.0,
    rebalance_band=3.0,
    # 1 回の損切りは 資産の size × stop_k × ATR ≒ 0.1〜0.2%。日次 2% は約 10〜15 連敗ぶん
    # 止まるのは 1 日 2% 減のときだけで、24 時間後に自動で再開する。
    # ドローダウンでは止めない (2026-12-15 オーナーの指示で 10% の上限を外した)
    risk=Risk(max_drawdown=None, max_daily_loss=0.02, daily_loss_resume_hours=24.0),
    params={
        "entry_n": 60,  # 高値・安値を見る 1 分足の本数 (1 時間)
        "atr_n": 60,  # ATR の本数
        "break_k": 0.5,  # 高値・安値からこの × ATR 抜けたら入る (ひげ 1 本ぶんのだましを避ける)
        "stop_k": 4.0,  # 損切り: 入った値段から × ATR
        "trail_k": 6.0,  # トレーリング: いまの値段から × ATR
        "trail_step_k": 1.0,  # 損切りの線を動かす最小の幅 × ATR
        "min_atr_bps": 2.0,  # ATR がこれ未満なら入らない
        "cooldown_min": 30,  # 手仕舞いのあと入らない時間
        "max_hold_min": 240,  # 時間切れ
        "max_entries_per_day": 12,  # 1 日 (UTC) に入る回数の上限
        "size": 0.5,  # 資産に対する持ち高の比率
    },
    strategy=strategy,
)
