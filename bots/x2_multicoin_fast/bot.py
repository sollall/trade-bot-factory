"""
x2_multicoin (Hyperliquid 先物 4 銘柄のマーケットメイク「X2 (BTC 連動版)」) の高頻度版。5 秒ごとに呼ばれる。

戦略の中身は bots/x2_multicoin と同じ (幅 k·σ、BTC 連動の中心ずらし、片側の見送り、在庫の上限、パラメータ、
資金と歯止め)。秒単位で動くことで良くなるはずの所だけを変えてある。元の bot は変えずに paper で並べて比べる。

同じ所:
- 足は 5 分足。σ は直近 sigma_bars 本、気配の基準は「直近の確定 5 分足の終値」。足が変わるまで基準は動かさない
  (5 秒ごとに中値を追いかけて置き直す形にはしない。幅が 5 分足の σ の 4 倍なので、追いかけるとまず約定しない)
- 幅 h = k·σ、中心は BTC の 15 分リターン × btc_beta だけずらす (±h まで)、終値から最低 min_offset_bps 離す
- 1 回の約定は max_inv_usd / max_inv ドル。買いの回数 - 売りの回数が ±max_inv に達した側は出さない
- 同じ側の約定は 5 分足 1 本に 1 回まで

変えた所 (x2_multicoin との違い。動きが変わるものだけ):
  1. BTC の合図を毎回測る: 「いまの BTC の値段 ÷ 15 分前までに確定した 5 分足の終値」。
     片側の見送り (X2) は毎回この値で決めるので、BTC の動きに最大 5 秒遅れで効く (元は次の 5 分足の確定まで効かない)。
     足の途中では、測る長さが 15〜20 分になる (15 分前ちょうどの値段は 5 分足からは取れないので、
     それより前で最後に確定した終値を使う)。5 分足の境目では元と同じ値
  2. 中心のずらしは、BTC が「いまのずらしに使っている値」から shift_step_bps 以上動いたときだけ更新する
     (毎回は動かさない)。毎回動かすと指値の値段が毎回わずかに変わり、5 秒ごとに全部置き直しになる。
     置き直しは本番では順番待ちの最後尾に並び直すことなので、少ないほうがよい。
     足の確定時は元と同じ値から始まる (バックテストでは元と同じ値段になる)。
     値を刻みに丸めるだけの形 (記憶を持たない) は採らなかった: BTC が刻みの境目の近くにいると毎回行き来して、
     偽の市場で試すと置き直しが多く残った。なので「使っている値」を state に持つ
  3. 在庫は約定した回にすぐ数え直す (元は次の足の確定時)。上限に達した側はその回から出さず、
     反対側の約定で枠が空けばその回から出す
  4. 足が変わるまで気配を置いたままにする (元は足 1 本ごとに必ず出し直す。値段は足ごとに変わるので実質同じ)。
     置けなかった側 (post-only の拒否) は、値段が戻れば同じ足の中で置かれる (元はその足は置けないまま)
  5. 鮮度: BTC か銘柄の「直近の確定足」が届いていなければ気配を出さない (BTC なら全銘柄)。
     足の取り直しに失敗して古い足で呼ばれた回は、置いてある気配もここで引っ込む

【同じ側は 1 足に 1 回まで】 高頻度の経路では、約定した側の指値は値段が戻ればまた置けて、同じ足の中で何度も
約定しうる。同じ足の中では基準も σ も変わらないので、それは「同じ値段で同じ判断を繰り返して在庫を積む」だけになる
(5 秒ごとの値段が指値の前後で振れると、1 分で上限まで積む)。元の 5 分足版は 1 足に片側 1 回までなので、
移植としてそれに合わせた。約定した側は、その足が終わるまで出さない。

【state】 ctx.state は中身が変わった回だけ DB に書かれる。書き換えるのは、約定があった回、
中心のずらしを更新した回 (上の 2。足の中で BTC が shift_step_bps 動くごと)、
停止の手仕舞い・清算で持ち高が消えたあとの数え直しだけ。
  inv:   銘柄 -> 買いの回数 - 売りの回数
  hit:   "銘柄:buy" / "銘柄:sell" -> 最後に約定した足の開始時刻 (ms)。その足のあいだ、その側は出さない
  shift: [足の開始時刻 (ms), その足の確定後の BTC の動きのうち中心のずらしに反映済みの分 (対数リターン)]

【バックテストとの違い】 バックテストは 5 分足 1 本に 1 回だけ呼ばれ (ctx.time = 足の確定時刻、いまの値段 = 終値)、
気配は次の足 1 本・高値と安値で約定を判定する。この呼ばれ方では元の x2_multicoin と同じ気配になる
(移植の確認用。tests/test_x2_multicoin_fast.py)。秒単位の動き (上の 1〜4) はバックテストには出ない。
paper の約定は 5 秒ごとの中値 1 点で判定するので、足の高値・安値で判定する元の bot より少なく出る。

【本番 (live) について】 deploy は ["paper"] だけ。気配の本番発注は未実装 (bots/x2_multicoin/bot.py の冒頭と同じ)。
"""

import math

from tbf import Bot, Context, Decision, Fees, Quote, Risk, perp
from tbf.core.types import TIMEFRAME_MS

TIMEFRAME = "5m"
# 気配を出す銘柄と、合図に使うだけの銘柄
COINS = ("ETH", "LINK", "AVAX", "SOL")
LEAD = "BTC"

# 以下 3 つは bots/x2_multicoin と同じ値 (bot 間で共有するモジュールは作れないので写してある)
# Hyperliquid の基本ティア: テイカー 4.5bps / メイカー 1.5bps。スリッページは停止時の成行の手仕舞いにだけ効く
FEES = Fees(taker_rate=0.00045, slippage_bps=2.0, maker_rate=0.00015)
# 維持証拠金率 = 最大レバレッジの逆数の半分
MAINTENANCE = {"BTC": 0.0125, "ETH": 0.02, "SOL": 0.025, "LINK": 0.05, "AVAX": 0.05}
# 持ち高の評価額が max_inv_usd のこの倍を超えた側は気配を出さない (在庫の数え違い・値段の急変への二重の歯止め)
INV_GUARD = 1.25


def sigma_of(closes: list, n: int):
    """直近 n 本の対数リターンの標準偏差 (不偏)。足りなければ None"""
    if len(closes) < n + 1:
        return None
    w = closes[-(n + 1) :]
    if min(w) <= 0:
        return None
    rets = [math.log(b / a) for a, b in zip(w, w[1:])]
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))


def quote_prices(mid: float, sigma: float, lead_ret: float, p: dict):
    """(買い指値, 売り指値)。幅が出ない (σ = 0) ときは None"""
    h = p["k"] * sigma
    if h <= 0:
        return None
    shift = min(max(p["btc_beta"] * lead_ret, -h), h)
    center = mid * (1 + shift)
    floor = p["min_offset_bps"] / 10_000
    return min(center * (1 - h), mid * (1 - floor)), max(center * (1 + h), mid * (1 + floor))


def lead_returns(candles: list, price: float, now: int, lag_ms: int, tf: int):
    """BTC のリターンを 2 つに分けて返す: (足の確定時までのぶん, そのあといまの値段までのぶん)。足すと
    「いまの値段 ÷ now の lag_ms 前までに確定していた足の終値」の対数リターン。

    前半は足が変わるまで同じ値で、元の x2_multicoin が使う値そのもの。後半は毎回変わる (足の確定時は 0)。
    足が無い・値段がおかしいときは (0, 0)。
    """
    if not candles or price <= 0 or candles[-1].close <= 0:
        return 0.0, 0.0
    target = now - lag_ms - tf  # この時刻までに始まった足は、lag_ms 前には確定している
    past = next((c for c in reversed(candles) if c.time <= target), None)
    if past is None or past.close <= 0:
        return 0.0, 0.0
    last = candles[-1].close
    return math.log(last / past.close), math.log(price / last)


def shift_since_close(state: dict, period: int, since: float, step_bps: float) -> float:
    """足の確定後の BTC の動き since のうち、中心のずらしに反映する分。

    反映済みの値から step_bps 以上離れたときだけ、いまの値に更新する (そのとき state を書く)。
    それまでは同じ値を返すので、指値は 1 ビットも変わらず置いたままになる。足が変わったら 0 から
    (state は書かない。記録の足が違えば 0 とみなす)。
    """
    step = step_bps / 10_000
    if step <= 0:
        return since
    rec = state.get("shift")
    used = rec[1] if rec and rec[0] == period else 0.0
    if abs(since - used) >= step:
        used = since
        state["shift"] = [period, used]
    return used


def count_fills(ctx: Context, tf: int) -> None:
    """約定を在庫と「その足で約定した側」に数える。state を書き換えるのは、数が変わるときだけ"""
    s = ctx.state
    if ctx.fills:
        inv, hit = s.setdefault("inv", {}), s.setdefault("hit", {})
        for f in ctx.fills:
            inv[f.instrument] = inv.get(f.instrument, 0) + (1 if f.side == "buy" else -1)
            # 約定した気配が置いてあった足。足の境目ちょうどの約定は、前の足に置いてあった気配のもの
            # (バックテストの約定時刻は足の開始時刻なので、同じ式で「前の足」になり、次の足の気配は妨げない)
            hit[f"{f.instrument}:{f.side}"] = (f.time - 1) // tf * tf
    inv = s.get("inv")
    if inv:
        for coin in COINS:
            if inv.get(coin) and ctx.holding(coin).qty == 0:
                inv[coin] = 0  # 停止時の手仕舞い・清算のあとは数え直す


def strategy(ctx: Context):
    p = ctx.params
    tf = TIMEFRAME_MS[TIMEFRAME]
    period = ctx.time // tf * tf  # いま気配を置いている足の開始時刻
    last_bar = period - tf  # 直近の確定足の開始時刻。これが届いていなければ足が古い

    count_fills(ctx, tf)
    inv, hit = ctx.state.get("inv", {}), ctx.state.get("hit", {})

    # BTC の足が新しくなければ合図が古い。全銘柄で気配を出さない (置いてあるものも引っ込める)
    lead = ctx.series(LEAD)
    lead_px = ctx.prices.get(LEAD)
    if not lead or lead[-1].time != last_bar or not lead_px or lead_px <= 0:
        return Decision(quotes={}, reason="no fresh BTC candle")
    at_close, since = lead_returns(lead, lead_px, ctx.time, p["btc_lag_bars"] * tf, tf)
    skip_ret = at_close + since  # 片側の見送りは毎回いまの値で決める
    shift_ret = at_close + shift_since_close(ctx.state, period, since, p["shift_step_bps"])
    skip = p["btc_skip_bps"] / 10_000

    unit = p["max_inv_usd"] / p["max_inv"]
    guard = p["max_inv_usd"] * INV_GUARD
    quotes = {}
    for coin in COINS:
        cs = ctx.series(coin)
        if not cs or cs[-1].time != last_bar:
            continue  # この銘柄の足が届いていない
        base = cs[-1].close
        sigma = sigma_of([c.close for c in cs], p["sigma_bars"])
        prices = quote_prices(base, sigma, shift_ret, p) if sigma else None
        if prices is None:
            continue
        bid, ask = prices
        n = inv.get(coin, 0)
        held_usd = ctx.holding(coin).qty * (ctx.prices.get(coin) or base)
        if skip_ret < -skip or n >= p["max_inv"] or held_usd >= guard or hit.get(f"{coin}:buy") == period:
            bid = None
        if skip_ret > skip or n <= -p["max_inv"] or held_usd <= -guard or hit.get(f"{coin}:sell") == period:
            ask = None
        if bid is not None or ask is not None:
            quotes[coin] = Quote(bid, ask, unit, p["through_bps"])
    return Decision(quotes=quotes, reason=f"btc 15m {skip_ret * 10_000:+.1f}bps")


bot = Bot(
    id="x2_multicoin_fast",
    description="x2_multicoin の高頻度版 (5 秒ごと)。BTC の合図と在庫を秒単位で反映する。ETH / LINK / AVAX / SOL",
    instruments={
        **{c: perp(c, fees=FEES, maintenance_margin=MAINTENANCE[c]) for c in COINS},
        LEAD: perp(LEAD, maintenance_margin=MAINTENANCE[LEAD]),  # 合図だけ。売買しない
    },
    interval=5,  # 秒。Hyperliquid の allMids を 5 秒に 1 回 (1 リクエストで全銘柄)
    timeframe=TIMEFRAME,
    lookback=64,  # σ に 61 本、BTC の 15 分前に 4 本。足が 1〜2 本欠けても動く余裕
    # ---- 大きさと歯止め (x2_multicoin と同じ値。並べて比べられるようにする) ----
    capital=1000,
    leverage=1.0,
    deploy=["paper"],
    risk=Risk(
        # UTC の 1 日で資金の 4% (= 40 USD) を失ったら停止して成行で手仕舞う
        max_daily_loss=0.04,
        # ピークから 15% (= 150 USD) 下げたら停止
        max_drawdown=0.15,
        flatten_on_halt=True,
    ),
    params={
        # ---- 戦略 (x2_multicoin と同じ) ----
        "k": 4.0,  # 気配の幅 = k × σ
        "sigma_bars": 60,  # σ を測る 5 分足の本数
        "btc_lag_bars": 3,  # BTC のリターンを測る長さ (5 分足 3 本 = 15 分)
        "btc_beta": 0.5,  # 中心をずらす量 = BTC の 15 分リターン × これ
        "btc_skip_bps": 15.0,  # BTC の 15 分リターンがこれを超えたら、逆らう側の気配を出さない
        "min_offset_bps": 0.5,  # 気配は終値から最低これだけ離す
        "through_bps": 0.2,  # 約定とみなすのに必要な突き抜け (板の順番待ちの見積もり)
        # ---- 大きさ (1 銘柄あたり。x2_multicoin と同じ) ----
        "max_inv_usd": 200.0,  # 在庫の上限 (USD)。4 銘柄で最大 800 USD
        "max_inv": 5,  # 上限までの回数。1 回の約定は max_inv_usd / max_inv = 40 USD
        # ---- 高頻度版だけ ----
        # 足の途中で中心のずらしを更新する幅 (BTC の動き, bps)。BTC がこれだけ動いたら指値を × btc_beta (= 7.5bps) 動かす。
        # 見送りの閾値 (btc_skip_bps) と同じ大きさにしてある。成績を見て選んだ値ではない (バックテストは足の境目しか
        # 見ないので、この値は効かない)。決め方は「更新が足 1 本に 1 回くらい (= 元の出し直しと同じくらいの回数) に
        # 収まること」。偽の市場で数えると 5bps で足 1 本に約 7 回、10bps で約 2.5 回、15bps で 1〜1.5 回、20bps で 0.5〜0.9 回
        # (2026-11 の BTC は 5 分足の値幅の中央値が 16〜20bps)。0 なら毎回更新 (= BTC が動くたびに全部置き直し)
        "shift_step_bps": 15.0,
    },
    strategy=strategy,
)
