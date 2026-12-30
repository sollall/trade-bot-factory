"""
Hyperliquid 無期限先物の低頻度マーケットメイク「X2 (BTC 連動版)」を 4 銘柄 (ETH / LINK / AVAX / SOL) で回す。

5 分足が確定するたびに、銘柄ごとに買いと売りの指値 (気配) を 1 本ずつ出し、次の足 1 本のあいだ置く。

- 幅: 直近 sigma_bars 本の 5 分足リターンの標準偏差 σ に k を掛けた h = k·σ。中心から ±h に置く
- 中心 (BTC 連動): 終値を「BTC の直近 15 分リターン × btc_beta」だけずらす (ずらす量は ±h まで)。
  BTC が先に動いたぶん、アルトも同じ向きに動くとみて気配を寄せる
- 片側を出さない (X2): BTC の 15 分リターンが +btc_skip_bps を超えたら売りを、-btc_skip_bps を下回ったら
  買いを出さない (BTC に逆らう側で約定すると、そのまま持っていかれやすい)
- 在庫: 1 回の約定は max_inv_usd / max_inv ドル。買いの回数 - 売りの回数が ±max_inv に達した側は出さない
- 気配は終値から最低 min_offset_bps は離す

約定の判定はフレームワーク側 (tbf.core.portfolio.quote_fills): 次の足の始値がすでに指値を越えていたら
置けない / 次の足が指値を through_bps 突き抜けたら置いた値段でメイカー約定。バックテストと paper で同じ。

BTC は合図に使うだけで売買しない (instruments に入れてあるのは 5 分足を取るため)。

元の実装は paper で動かしている eth_x2 (k=4, 5 分足, σ 60 本, BTC 連動 + 片側見送り)。銘柄の組は
下調べで ETH+LINK+AVAX+SOL を選んだ。元の実装との違い:
  - BTC の 15 分リターンを 1 分足ではなく 5 分足の終値から取る (5 分足の境目では同じ値)
  - 在庫の上限に達した側は、その足のあいだ出さない (元の実装は、同じ足の中で反対側が先に約定して
    枠が空けば出したことにする。板に置き直す時間は無いので、こちらは出さない側に倒してある)
  - 持ち高の評価額が max_inv_usd × INV_GUARD を超えた側も出さない (在庫の数え違いへの二重の歯止め)
  - ファンディングの受け払いが口座に入る (元の実装は無視)

【本番 (live) について】 deploy は ["paper"] だけ。オーナーは live も希望しているが、いまのフレームワークは
Hyperliquid 先物の本番発注 (板に指値を置く・取り消す・約定を照合する) を持っていない
(tbf/worker/brokers.py の LIVE_SUPPORTED は Binance 現物の成行だけ)。"live" を足すと
scripts/check_bots.py が止まり、他の bot のデプロイも巻き込む。発注が実装されたら deploy に "live" を
足すだけで同じ大きさ・同じ歯止めで動くよう、下の資金と上限は本番を想定した小さい値にしてある。
"""

import math

from tbf import Bot, Context, Decision, Fees, Quote, Risk, perp
from tbf.core.types import TIMEFRAME_MS

TIMEFRAME = "5m"
# 気配を出す銘柄と、合図に使うだけの銘柄
COINS = ("ETH", "LINK", "AVAX", "SOL")
LEAD = "BTC"

# Hyperliquid の基本ティア: テイカー 4.5bps / メイカー 1.5bps。スリッページは停止時の成行の手仕舞いにだけ効く
FEES = Fees(taker_rate=0.00045, slippage_bps=2.0, maker_rate=0.00015)
# 維持証拠金率 = 最大レバレッジの逆数の半分 (2026-11-29 に Hyperliquid の meta で確認:
# BTC 40 倍 / ETH 25 倍 / SOL 20 倍 / LINK 10 倍 / AVAX 10 倍)
MAINTENANCE = {"BTC": 0.0125, "ETH": 0.02, "SOL": 0.025, "LINK": 0.05, "AVAX": 0.05}

# 持ち高の評価額が max_inv_usd のこの倍を超えた側は気配を出さない。ふだんは max_inv (回数) の上限が
# 先に効くので当たらない。在庫の数え違い・値段の急変への二重の歯止め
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


def lead_return(candles: list, lag_ms: int) -> float:
    """最後の足の終値と、その lag_ms 前に確定していた足の終値との対数リターン。足が無ければ 0"""
    if not candles:
        return 0.0
    target = candles[-1].time - lag_ms
    past = next((c for c in reversed(candles) if c.time <= target), None)
    if past is None or past.close <= 0 or candles[-1].close <= 0:
        return 0.0
    return math.log(candles[-1].close / past.close)


def quote_prices(mid: float, sigma: float, lead_ret: float, p: dict):
    """(買い指値, 売り指値)。幅が出ない (σ = 0) ときは None"""
    h = p["k"] * sigma
    if h <= 0:
        return None
    shift = min(max(p["btc_beta"] * lead_ret, -h), h)
    center = mid * (1 + shift)
    floor = p["min_offset_bps"] / 10_000
    return min(center * (1 - h), mid * (1 - floor)), max(center * (1 + h), mid * (1 + floor))


def strategy(ctx: Context):
    p = ctx.params
    tf = TIMEFRAME_MS[TIMEFRAME]
    last_bar = ctx.time - tf  # いま確定した足の開始時刻

    # 在庫 (買いの回数 - 売りの回数)。前の足で約定した気配を数える
    inv = ctx.state.setdefault("inv", {})
    for f in ctx.fills:
        inv[f.instrument] = inv.get(f.instrument, 0) + (1 if f.side == "buy" else -1)
    for coin in COINS:
        if coin not in inv or ctx.holding(coin).qty == 0:
            inv[coin] = 0  # 停止時の手仕舞い・清算のあとは数え直す

    # BTC の足が新しくなければ合図が古い。その足は全銘柄で気配を出さない
    lead = ctx.series(LEAD)
    if not lead or lead[-1].time != last_bar:
        return Decision(quotes={}, reason="no fresh BTC candle")
    lead_ret = lead_return(lead, p["btc_lag_bars"] * tf)
    skip = p["btc_skip_bps"] / 10_000

    unit = p["max_inv_usd"] / p["max_inv"]
    quotes = {}
    for coin in COINS:
        cs = ctx.series(coin)
        if not cs or cs[-1].time != last_bar:
            continue  # この銘柄の足が届いていない
        sigma = sigma_of([c.close for c in cs], p["sigma_bars"])
        prices = quote_prices(cs[-1].close, sigma, lead_ret, p) if sigma else None
        if prices is None:
            continue
        bid, ask = prices
        held_usd = ctx.holding(coin).qty * cs[-1].close
        guard = p["max_inv_usd"] * INV_GUARD
        if lead_ret < -skip or inv[coin] >= p["max_inv"] or held_usd >= guard:
            bid = None
        if lead_ret > skip or inv[coin] <= -p["max_inv"] or held_usd <= -guard:
            ask = None
        if bid is not None or ask is not None:
            quotes[coin] = Quote(bid, ask, unit, p["through_bps"])
    return Decision(quotes=quotes, reason=f"btc 15m {lead_ret * 10_000:+.1f}bps")


bot = Bot(
    id="x2_multicoin",
    category="マーケットメイク",
    description="Hyperliquid 先物の低頻度マーケットメイク X2 (BTC 連動) を ETH / LINK / AVAX / SOL で",
    instruments={
        **{c: perp(c, fees=FEES, maintenance_margin=MAINTENANCE[c]) for c in COINS},
        LEAD: perp(LEAD, maintenance_margin=MAINTENANCE[LEAD]),  # 合図だけ。売買しない
    },
    timeframe=TIMEFRAME,
    lookback=64,  # σ に 61 本、BTC の 15 分前に 4 本。足が 1〜2 本欠けても動く余裕
    # ---- 大きさと歯止め (本番を想定した小さい値。paper も同じ値で回して、そのまま比べられるようにする) ----
    # この bot に割り当てる資金 (USD)。建玉の上限は下の max_inv_usd × 4 銘柄 = 800 USD なので、
    # 全銘柄が同じ向きに上限まで積んでも資金の 0.8 倍 (レバレッジ 1 倍未満)
    capital=1000,
    leverage=1.0,
    # オーナーの指示は「paper と本番」だが、本番の発注が未実装なので paper だけ (ファイル冒頭のコメント)
    deploy=["paper"],
    risk=Risk(
        # UTC の日初資産から 6% 下落したら成行で手仕舞いし、日次停止から 24 時間後に再開する
        max_daily_loss=0.06,
        daily_loss_resume_hours=24.0,
        # ドローダウンでは止めない (2026-12-15 オーナーの指示で 15% の上限を外した)。残る歯止めは上の 1 日 6% 減の停止
        max_drawdown=None,
        flatten_on_halt=True,
    ),
    params={
        # ---- 戦略 (eth_x2 と同じ) ----
        "k": 4.0,  # 気配の幅 = k × σ
        "sigma_bars": 60,  # σ を測る 5 分足の本数
        "btc_lag_bars": 3,  # BTC のリターンを測る長さ (5 分足 3 本 = 15 分)
        "btc_beta": 0.5,  # 中心をずらす量 = BTC の 15 分リターン × これ
        "btc_skip_bps": 15.0,  # BTC の 15 分リターンがこれを超えたら、逆らう側の気配を出さない
        "min_offset_bps": 0.5,  # 気配は終値から最低これだけ離す
        "through_bps": 0.2,  # 約定とみなすのに必要な突き抜け (板の順番待ちの見積もり)
        # ---- 大きさ (1 銘柄あたり) ----
        "max_inv_usd": 200.0,  # 在庫の上限 (USD)。4 銘柄で最大 800 USD
        "max_inv": 5,  # 上限までの回数。1 回の約定は max_inv_usd / max_inv = 40 USD
    },
    strategy=strategy,
)
