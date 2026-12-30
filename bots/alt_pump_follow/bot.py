"""
TradingView のインジケーター「alt pump search」が点灯したアルトを数日見張り、日足で上げた翌日にロングする
(OKX 無期限先物, paper)。

アラートは Webhook で受ける (POST /api/signals/alt_pump_follow。docs/vps.md)。点灯ですぐには買わない。

1. 見張る: 通知が届いた銘柄を watch_days 日のあいだ見張る
2. 上げの確認: 日足 (UTC 区切り) が確定するたびに見て、その 1 日で前日の終値から confirm_rise 以上上がっていたら買う。
   足の確定直後に成行で入るので、「上げた日の翌日の始まり」に買うことになる
   - 数えるのは点灯より後に始まった日足だけ (点灯した当日の足は数えない)。その watch_days 本を見終えたら見張りをやめる
   - 上げた日でも次のときは買わず、見張りは続ける: 持っている銘柄数が max_positions に達している /
     いまの値段が終値より max_chase 以上高い / 足の確定から ENTRY_WINDOW 以上たっている (bot が止まっていたなど)
3. 降りる: 建ててからの高値から trail_stop 下がった (建値から始めるので、最初は損切りと同じ。1 分ごとに見る) /
          建ててから hold_days 日たった

通知を見送るのは: OKX の USDT 無期限に無い銘柄 / すでに持っている・見張っている銘柄 / 手仕舞ってから cooldown_days 日たっていない銘柄 /
watch_days より古い通知。
見送った通知と、買わずに終わった見張りは、理由つきで state の "skipped" に直近 50 件残る
(GET /api/bots/alt_pump_follow の state.strategy_state)。why の意味:
  unknown / held / watching / cooldown / stale  … 通知を見送った
  no rise  … watch_days 本見たが、買えずに終わった
  full / chase / late  … 上げた日は来たが買わなかった (上の 3 つ。見張りは続く)
- 見張り中に同じ銘柄がもう一度点灯しても、見張りは延びない (最初の点灯から数える)。

【近似と注意】
- 判断は日足だが、interval を付けた「高頻度 bot」にしてある (VPS だけで動く)。1 分ごとに値段を見て
  トレーリングストップを効かせるためと、通知の受け口が VPS にしか無いため。
- インジケーターの点灯の履歴が無いので、**この戦略そのものはバックテストできない**。
  params の proxy_pump_pct はバックテスト専用の代役で、「日足 1 本で前日の終値から proxy_pump_pct 以上上がった」を
  点灯の代わりにする。入り方・出方の動きを確かめるためのもので、インジケーターの成績の見積もりではない。
  バックテストでは値段を見るのは日足 1 本に 1 回なので、ストップは実際より遅く・深くなる。
- OKX のファンディング履歴は直近 3 か月ほどしか無い。それより前のバックテストはファンディングが入らない。
- 値段は OKX の直近約定値。スリッページは既定より大きく見ている (PUMP_FEES。実測ではなく仮置き)。
- 銘柄は bot の側では絞らない (2026-12-26 オーナーの指示。絞るのは TradingView のアラートの側)。
  OKX の USDT 無期限にあれば、BTC・ETH や株・金の銘柄でも通知が来れば見張る。名前は通知の通貨名のまま探すので、
  1000PEPE のように取引所で呼び名が違うものは見つからず、unknown で見送る。
- COINS はバックテストの対象 (2026-12-06 時点で出来高が多いアルト) と、日足の区切りを見る主銘柄 (先頭の SOL) にだけ使う。
- params と risk の値はどれも仮置き (スイープしていない)。歯止めの固定値ではない。
"""

from tbf import Bot, Context, Decision, Fees, Risk, perp
from tbf.core.types import HOUR

DAY = 24 * HOUR
SKIP_LOG = 50
# 日足の確定からこれ以上たっていたら、その足では買わない (止まっていた bot が、何時間も遅れて買いに行かないように)
ENTRY_WINDOW = 6 * HOUR

COINS = (
    "SOL", "XRP", "DOGE", "ZEC", "HYPE", "STRK", "NEAR", "PEPE", "BNB", "SUI", "TRUMP", "PUMP",
    "UNI", "ALGO", "ADA", "WLD", "BCH", "LINK", "ENA", "FIL", "LTC", "ARB", "AAVE", "AVAX",
)  # fmt: skip

# テイカー 0.05% (OKX 基本ティア。公式ページとは未照合) + 成行のスリッページ 15bps (仮置き)
PUMP_FEES = Fees(0.0005, 15.0)


def exit_reason(px: float, pos: dict, now: int, p: dict):
    """手仕舞う理由。持ち続けるなら None。pos は {"t": 建てた時刻, "entry": 建値, "peak": 建ててからの高値}"""
    if px <= pos["peak"] * (1 - p["trail_stop"]):
        return f"trail {(px / pos['entry'] - 1) * 100:+.1f}%"
    if now - pos["t"] >= p["hold_days"] * DAY:
        return f"time {(px / pos['entry'] - 1) * 100:+.1f}%"
    return None


def skip_reason(sig: dict, now: int, listed, held, watching, cool: dict, p: dict):
    """この通知で見張りを始めない理由。始めるなら None"""
    c = sig.get("symbol")
    if c not in listed:
        return "unknown"
    if now - sig.get("time", 0) > p["watch_days"] * DAY:
        return "stale"
    if c in held:
        return "held"
    if c in watching:
        return "watching"
    if cool.get(c, 0) > now:
        return "cooldown"
    return None


def day_rise(bars: list):
    """直近の確定した日足 1 本の上げ (前日の終値比)。足りなければ None"""
    if len(bars) < 2 or bars[-2].close <= 0:
        return None
    return bars[-1].close / bars[-2].close - 1


def proxy_signals(ctx: Context) -> list:
    """バックテスト専用の代役: 直近の日足 1 本で proxy_pump_pct 以上上がった銘柄を、その足の確定時に点灯したとみなす"""
    pct = ctx.params.get("proxy_pump_pct")
    if not pct:
        return []
    out = []
    for c in ctx.instruments:
        r = day_rise(ctx.series(c))
        if r is not None and r >= pct:
            out.append({"time": ctx.time, "symbol": c, "data": {}})
    return out


def strategy(ctx: Context):
    p, now = ctx.params, ctx.time
    pos, cool, watch = ctx.state.get("pos", {}), ctx.state.get("cool", {}), ctx.state.get("watch", {})
    new_pos, new_cool, new_watch = {}, {c: t for c, t in cool.items() if t > now}, {}
    exits, entries, skipped = [], [], []

    # --- 持っている銘柄: 高値を更新し、出口を見る (毎回) ---
    for c in ctx.instruments:
        h = ctx.holding(c)
        px = ctx.prices.get(c)
        if h.qty == 0:
            continue  # 清算・停止で消えた持ち高は pos からも落ちる
        st = dict(pos.get(c) or {"t": now, "entry": h.avg_price, "peak": h.avg_price})
        if not px or px <= 0:
            new_pos[c] = st
            continue
        st["peak"] = max(st["peak"], px)
        why = exit_reason(px, st, now, p)
        if why:
            exits.append(f"{c} {why}")
            new_cool[c] = now + p["cooldown_days"] * DAY
        else:
            new_pos[c] = st

    # --- 日足が新しく確定した回だけ: 見張っている銘柄の上げを見る (この回に届いた通知は、まだ数えない) ---
    bars = ctx.candles
    last = bars[-1].time if bars else None
    new_bar = last is not None and last != ctx.state.get("bar")
    for c, w0 in watch.items():
        if c in new_pos:
            continue
        w = dict(w0)
        cs = ctx.series(c)
        # 点灯より後に始まった日足だけ数える (足の確定で鳴るアラートは足の始まりの少しあとに届くので、1 時間は大目に見る)
        if new_bar and last + HOUR >= w["t"]:
            w["n"] = w.get("n", 0) + 1
            r = day_rise(cs) if cs and cs[-1].time == last else None
            if r is not None and r >= p["confirm_rise"]:
                px = ctx.prices.get(c)
                if now - (last + DAY) > ENTRY_WINDOW or not px or px <= 0:
                    why = "late"
                elif px > cs[-1].close * (1 + p["max_chase"]):
                    why = "chase"
                elif len(new_pos) >= p["max_positions"]:
                    why = "full"
                else:
                    new_pos[c] = {"t": now, "entry": px, "peak": px}
                    entries.append(f"{c} day {r * 100:+.1f}%")
                    continue
                skipped.append({"t": now, "symbol": c, "why": why})
        # 見張りの長さは日足の本数で数える (点灯の時刻で長さが変わらないように)。
        # 足が取れない日が続いても終わるよう、日数でも切る
        if w.get("n", 0) >= p["watch_days"] or now - w["t"] >= (p["watch_days"] + 2) * DAY:
            skipped.append({"t": now, "symbol": c, "why": "no rise"})
        else:
            new_watch[c] = w

    # --- 通知: 届いた順に、見張りを始める ---
    signals = list(ctx.signals) + (proxy_signals(ctx) if ctx.mode == "backtest" and new_bar else [])
    for sig in signals:
        c = sig.get("symbol")
        why = skip_reason(sig, now, ctx.prices, new_pos, new_watch, new_cool, p)
        if why is None:
            new_watch[c] = {"t": sig.get("time", now), "n": 0}
        else:
            skipped.append({"t": now, "symbol": str(c)[:20], "why": why})

    # state は中身が変わった回だけ DB に書かれるので、変わらないときは触らない
    if new_bar:
        ctx.state["bar"] = last
    if new_pos != pos:
        ctx.state["pos"] = new_pos
    if new_cool != cool:
        ctx.state["cool"] = new_cool
    if new_watch != watch:
        ctx.state["watch"] = new_watch
    if skipped and ctx.mode != "backtest":
        ctx.state["skipped"] = (ctx.state.get("skipped", []) + skipped)[-SKIP_LOG:]
    if not exits and not entries:
        return None

    # 持ち続ける銘柄は「いまの比率のまま」(値動きでずれた分を売買しない)。新しく建てる銘柄だけ weight。
    # 書かなかった銘柄 (= 降りる銘柄) は 0 になる
    new = {e.split()[0] for e in entries}
    weights = {c: (p["weight"] if c in new else ctx.weight(c)) for c in new_pos}
    reason = "; ".join([f"exit {e}" for e in exits] + [f"enter {e}" for e in entries])
    return Decision(weights=weights, reason=reason[:300])


def okx_perp(coin: str):
    return perp(f"{coin}-USDT-SWAP", venue="okx", maintenance_margin=0.05, fees=PUMP_FEES)


bot = Bot(
    id="alt_pump_follow",
    category="急騰追い",
    description="alt pump search (TradingView) の点灯を Webhook で受け、数日見張って日足で上げた翌日にロング (OKX 先物)",
    # 別名は通知の symbol と同じ通貨名。急騰するアルトは最大レバレッジが低いことがあるので維持証拠金率は高めに置く
    instruments={c: okx_perp(c) for c in COINS},
    # COINS に無い銘柄も、通知が届けばその場で扱う
    any_instrument=okx_perp,
    # 1 分ごとに値段を見る (トレーリングストップ用)。判断に使う日足は 1 日 1 回だけ取り直す
    interval=60,
    timeframe="1d",
    lookback=2,
    capital=1000,
    # weight × max_positions = 0.6 倍まで。レバレッジは掛けない
    leverage=1.0,
    # 比率のずれを勝手に戻させない (既定の 1.5 だと、合計 0.67 倍未満の持ち高をバックテストが毎足 weight へ戻してしまう)
    rebalance_band=1e9,
    rebalance_threshold=0.03,
    # 2026-12-15 に deploy から外したが、2026-12-24 オーナーの指示で paper に戻した (TradingView の通知が 404 になっていたため)
    deploy=["paper"],
    # 止まるのは 1 日 8% 減のときだけで、24 時間後に自動で再開する。
    # ドローダウンでは止めない (2026-12-15 オーナーの指示で 25% の上限を外した)
    risk=Risk(max_drawdown=None, max_daily_loss=0.08, daily_loss_resume_hours=24.0),
    params={
        "watch_days": 5,  # 点灯してから見張る日数
        "confirm_rise": 0.05,  # 日足 1 本でこれだけ上げたら、翌日の始まりに買う
        "max_chase": 0.05,  # 買うときの値段が、上げた日の終値よりこれ以上高ければ見送る
        "weight": 0.2,  # 1 銘柄に入れる資産の比率
        "max_positions": 3,
        "trail_stop": 0.15,  # 建ててからの高値からこれだけ下がったら降りる
        "hold_days": 7,
        "cooldown_days": 3,  # 降りた銘柄を見張り直すまで
        "proxy_pump_pct": 0.10,  # バックテスト専用の代役 (上のコメント)。paper / live では使われない
    },
    strategy=strategy,
)
