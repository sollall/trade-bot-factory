"""
高頻度 bot (Bot.interval): 確定足ごとではなく、サーバー内のループ (tbf.server の run_fast) で interval 秒ごとに戦略を呼ぶ。

毎分 tick (runner.tick / run_bot) とは別の経路。監視・リスク停止・発注・保存は runner のものをそのまま使う。
違うのは 3 つ:
  - 足とファンディングは確定足が変わったときだけ取り直す (毎回取ると取得元の流量制限を踏む)
  - DB に書くのは必要なときだけ (監視の 1 行は毎回。口座は約定か state の変化があったとき。equity 点は足 1 本に 1 点)
  - 同じエラーの記録・通知は 60 秒に 1 回まで (毎秒落ちると events と Webhook が溢れる)
"""

from __future__ import annotations

import json
import traceback
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from tbf.core.bot import Bot
from tbf.core.portfolio import equity, liquidate_venue, liquidated_venues, settle_funding
from tbf.core.step import run_step, utc_day
from tbf.core.types import TIMEFRAME_MS, Candle, FundingPoint
from tbf.worker.runner import FUNDING_WINDOW_MS, Runtime, auto_resume, fetch_prices, halt, halt_on_risk, rebalance, save

# 同じエラーを知らせる間隔
ERROR_NOTIFY_MS = 60_000
# 足の取り直しに失敗したあと、次に試すまでの間隔。失敗の多くは流量制限 (429) なので、毎秒叩き直すと悪化する
REFRESH_RETRY_MS = 10_000
# 足が確定した直後は、取得元がまだその足を返さないことがある (OKX は確定後 1〜3 秒ほど進行中の扱い)。
# 確定からこの時間までは、いちばん新しい足がそろうまで取り直す。過ぎたら、そろっていなくてもその足で進める
# (取引が止まった銘柄などで、いつまでも待ち続けないため)。待つのは長くても足の半分まで
# (短い足で次の確定まで待ち続けると、足がいつも 1 本遅れる取得元では戦略が一度も呼ばれなくなる)
FRESH_WAIT_MS = 120_000


@dataclass
class FastState:
    """高頻度 bot 1 つ分の、プロセス内だけの記憶 (再起動・リロードで消えてよいもの)"""

    # bars / funding を取ったときの確定足 (開始時刻 ms)。None = まだ取れていない
    candle: Optional[int] = None
    bars: dict[str, list[Candle]] = field(default_factory=dict)
    funding: dict[str, list[FundingPoint]] = field(default_factory=dict)
    # 取り直しに失敗したとき、次に試してよい時刻 (ms)
    retry_at: int = 0
    # エラーの文面 -> 最後に知らせた時刻 (ms)
    notified: dict[str, int] = field(default_factory=dict)
    # 持っているのに値段が取れない銘柄 (any_instrument の bot)。知らせるのは新しく取れなくなったときだけ
    no_price: set[str] = field(default_factory=set)


FastCache = dict[str, FastState]


def should_notify(st: FastState, msg: str, now: int) -> bool:
    """同じ文面のエラーは ERROR_NOTIFY_MS に 1 回だけ知らせる"""
    # 古い記録は捨てる (文面に数字が入るエラーで増え続けないように)
    for m in [m for m, t in st.notified.items() if now - t >= ERROR_NOTIFY_MS]:
        del st.notified[m]
    if msg in st.notified:
        return False
    st.notified[msg] = now
    return True


async def fast_tick(bots: Sequence[Bot], rt: Runtime, cache: FastCache) -> int:
    """高頻度の 1 回分。runner.tick と同じ形 (1 つの bot の失敗で他を止めない)。エラーになった bot 数を返す"""
    if not bots:
        return 0
    errors = 0

    async def failed(bot: Bot, e: Exception) -> None:
        nonlocal errors
        errors += 1
        msg = f"{bot.id}: {type(e).__name__}: {e}"
        if should_notify(cache.setdefault(bot.id, FastState()), msg, rt.now):
            print(msg, traceback.format_exc())
            await rt.store.add_event(bot.id, "error", msg, rt.now)
            await rt.notifier.send(f":warning: error {msg}")

    # any_instrument の bot は、いま関係のある銘柄だけに絞る。通知はここで読んだものだけを戦略へ渡す
    # (価格を取ったあとに届いた通知まで渡すと、値段の無い銘柄 = 取引所に無い銘柄と見分けがつかない)
    signals: dict[str, list[dict[str, Any]]] = {}
    ready = []
    for bot in bots:
        try:
            if bot.any_instrument:
                signals[bot.id] = await rt.store.pending_signals(bot.id)
                bot = await focus(bot, signals[bot.id], rt)
            ready.append(bot)
        except Exception as e:  # noqa: BLE001  1 つの bot の失敗で他を止めない
            await failed(bot, e)
    by_venue = await fetch_prices(ready, rt)
    for bot in ready:
        try:
            prices, missing = {}, []
            for alias, inst in bot.instruments.items():
                px = by_venue.get(inst.price_venue, {}).get(inst.price_symbol)
                if px and px > 0:
                    prices[alias] = px
                elif bot.any_instrument and alias != bot.primary:
                    missing.append(alias)
                else:
                    raise RuntimeError(f"no price for {inst}")
            if bot.any_instrument:
                await fill_missing_prices(bot, prices, missing, rt, cache)
                bot = bot.focused(prices)
            await run_fast_bot(bot, prices, rt, cache, signals.get(bot.id))
        except Exception as e:  # noqa: BLE001  1 つの bot の失敗で他を止めない
            await failed(bot, e)
    return errors


async def focus(bot: Bot, signals: Sequence[dict[str, Any]], rt: Runtime) -> Bot:
    """持っている・見張っている・通知が届いた銘柄だけにした bot"""
    row = await rt.store.get(bot.id)
    held = list(row.load_portfolio(bot).holdings) if row else []
    watch = json.loads(row.strategy_state).get("watch", {}) if row else {}
    return bot.focused([*held, *watch, *(s["symbol"] for s in signals)])


async def fill_missing_prices(bot: Bot, prices: dict[str, float], missing: Sequence[str], rt: Runtime, cache: FastCache) -> None:
    """値段が取れない銘柄のうち、持っているものは最後に分かった値段で埋める。
    1 銘柄の上場廃止や取引停止で、ほかの銘柄の損切りまで止めないため。持っていない銘柄は無いものとして扱う"""
    st = cache.setdefault(bot.id, FastState())
    row = await rt.store.get(bot.id) if missing else None
    held = row.load_portfolio(bot).holdings if row else {}
    last = row.prices() if row else {}
    stale = {a for a in missing if a in held}
    for a in stale:
        prices[a] = last.get(a) or held[a].avg_price
    new, st.no_price = sorted(stale - st.no_price), stale
    if new:
        msg = f"{bot.id}: 持っている銘柄の値段が取れません (上場廃止・取引停止かもしれません)。最後の値段で続けます: {', '.join(new)}"
        await rt.store.add_event(bot.id, "warn", msg, rt.now)
        await rt.notifier.send(f":warning: {msg}")


async def fetch_candle_data(
    bot: Bot, last_funding: int, rt: Runtime, held: Sequence[str] = ()
) -> tuple[dict[str, list[Candle]], dict[str, list[FundingPoint]]]:
    """戦略に渡す足とファンディング履歴を取る。口座には触らない (途中で落ちても何も変えない)。
    any_instrument の bot: 主銘柄以外の失敗では止めない (その銘柄だけ空になる)。ファンディングは主銘柄と held だけ取る
    (主銘柄は last_funding を進めるのに要る。進まないと、次に建てた銘柄に建てる前のぶんまで掛かる)"""
    now, tf = rt.now, TIMEFRAME_MS[bot.timeframe]
    funding = {}
    for alias, inst in bot.instruments.items():
        if inst.is_perp and (bot.any_instrument is None or alias == bot.primary or alias in held):
            since = min(last_funding, now - max(bot.lookback * tf, FUNDING_WINDOW_MS))
            try:
                funding[alias] = await rt.markets[inst.price_venue].funding(inst.price_symbol, since, now)
            except Exception as e:  # noqa: BLE001
                if bot.any_instrument is None or alias == bot.primary:
                    raise
                await rt.store.add_event(bot.id, "warn", f"{alias} のファンディングが取れないので、この回のぶんは入れずに進めます: {e}"[:300], now)
    bars = {}
    for alias, inst in bot.instruments.items():
        try:
            bars[alias] = await rt.markets[inst.price_venue].recent(inst.price_symbol, bot.timeframe, bot.lookback, now)
        except Exception as e:  # noqa: BLE001
            if bot.any_instrument is None or alias == bot.primary:
                raise
            print(f"{bot.id}: candles {alias} failed: {e}")
            bars[alias] = []  # 「まだ足がそろっていない」と同じ扱い (少し待って取り直し、だめなら知らせて進む)
    return bars, funding


async def run_fast_bot(bot: Bot, prices: dict[str, float], rt: Runtime, cache: FastCache, signals: Optional[list] = None) -> None:
    """signals を渡すと、その通知だけを戦略へ渡す (None なら、いま貯まっているもの)"""
    store, now = rt.store, rt.now
    row = await store.get_or_init(bot, now)
    pf = row.load_portfolio(bot)

    # --- 監視 (毎回。run_bot と同じ) ---
    eq = equity(pf, bot.instruments, prices)
    day = utc_day(now)
    if row.day != day:
        row.day, row.day_start_equity = day, eq
    row.peak_equity = max(row.peak_equity, eq)
    row.last_prices = json.dumps(prices)
    row.updated_at = now
    await store.save_monitor(row)
    if row.status != "running":
        await auto_resume(bot, row, eq, rt)
        return

    if rt.mode == "paper" and any(bot.instruments[a].is_perp for a in pf.holdings):
        venues = liquidated_venues(pf, bot.instruments, prices)
        if venues:
            for v in venues:
                liquidate_venue(pf, bot.instruments, v)
            await store.add_event(bot.id, "warn", f"liquidated on {', '.join(venues)}", now)
            await rt.notifier.send(f":boom: {bot.id} liquidated on {', '.join(venues)} (paper)")
            await rebalance(bot, row, pf, prices, {}, "liquidation", rt)
            return

    if await halt_on_risk(bot, row, eq, prices, rt):
        return

    # --- 足とファンディング (確定足が変わったときだけ取り直す) ---
    st = cache.setdefault(bot.id, FastState())
    # 足がそろっていないと戦略を呼ばない銘柄。any_instrument の bot は主銘柄だけ (上場したての銘柄で全体を止めない)
    need = [bot.primary] if bot.any_instrument else list(bot.instruments)
    tf = TIMEFRAME_MS[bot.timeframe]
    latest_closed = now // tf * tf - tf
    refresh_error: Optional[Exception] = None
    if st.candle != latest_closed and now >= st.retry_at:
        if row.last_funding == 0:
            row.last_funding = now
        try:
            bars, funding = await fetch_candle_data(bot, row.last_funding, rt, list(pf.holdings))
        except Exception as e:  # noqa: BLE001  古い足のまま続け、最後にエラーとして上げる
            refresh_error = e
            st.retry_at = now + REFRESH_RETRY_MS
        else:
            behind = sorted(a for a, cs in bars.items() if not cs or cs[-1].time < latest_closed)
            if behind and now < latest_closed + tf + min(FRESH_WAIT_MS, tf // 2):
                # まだ新しい足が出そろっていない。これを「取れた」ことにすると、次の足まで古い足のままになる
                st.retry_at = now + REFRESH_RETRY_MS
                bars = None
            elif behind and should_notify(st, "stale candles", now):
                # 待っても出そろわなかった。古い足で進めるが、黙っては進めない (この足の判断が抜けることがある)
                await store.add_event(bot.id, "warn", f"最新の確定足が取れないまま進めます: {behind[:10]}", now)
        if refresh_error is None and bars is not None:
            st.candle, st.bars, st.funding, st.retry_at = latest_closed, bars, funding, 0
            # ファンディングの受け払い。last_funding より新しいものだけなので、再起動で同じ足を取り直しても二重にならない
            for alias, hist in funding.items():
                for f in hist:
                    if f.time > row.last_funding:
                        settle_funding(pf, bot.instruments[alias], alias, f.rate, prices[alias] / (1 + f.premium))
            if funding:
                row.last_funding = max([row.last_funding] + [f.time for fs in funding.values() for f in fs])
            # last_candle は「最後に処理した確定足」。単一プロセスなので競合はしない (戻り値は見ない)
            await store.claim_candle(bot.id, latest_closed)
            # equity 点は足 1 本に 1 点
            await save(bot, row, pf, prices, latest_closed, rt)
            short = [a for a, cs in bars.items() if len(cs) < bot.lookback and a in need]
            if short:
                await store.add_event(bot.id, "warn", f"not enough candles for {short}", now)

    # --- 戦略 (毎回) ---
    ready = st.candle is not None and all(len(st.bars.get(a, [])) >= bot.lookback for a in need)
    if ready:
        before = row.strategy_state
        state = json.loads(before)
        if signals is None:
            signals = await store.pending_signals(bot.id)
        step = run_step(bot, now, st.bars, st.funding, pf, prices, state, rt.mode, signals=signals)  # type: ignore[arg-type]
        if signals:
            # 渡すのは 1 回だけ。このあとの発注が落ちても渡し直さない (同じ通知で何度も建てにいかない)
            await store.consume_signals(bot.id, signals[-1]["id"], now)
        if step.quotes is not None:
            raise RuntimeError("高頻度 bot (interval) は気配 (Decision.quotes) に未対応です")
        row.strategy_state = json.dumps(state)
        if step.targets is not None:
            try:
                # candle=None: 発注 ID は rt.now (この回の予定時刻) から作られる
                await rebalance(bot, row, pf, prices, step.targets, step.reason, rt)
            except Exception as e:
                if rt.mode == "live":
                    # 発注が通ったか分からないまま次の回 (数秒後) に新しい発注 ID で出し直すと二重発注になる。
                    # 毎分 tick は「同じ足は 1 回」で守られているが、ここには無いので止めて人に確認してもらう。
                    # 手仕舞いはしない (口座の記録が合っているか分からない状態で売買を重ねない)
                    await halt(bot, f"order failed: {type(e).__name__}: {e}"[:300], False, prices, rt)
                raise
        elif row.strategy_state != before:
            await save(bot, row, pf, prices, None, rt)

    if refresh_error is not None:
        stale = "古い足のまま続けます" if st.candle is not None else "足が無いので戦略は呼んでいません"
        raise RuntimeError(f"足の取り直しに失敗 ({stale}): {type(refresh_error).__name__}: {refresh_error}") from refresh_error
