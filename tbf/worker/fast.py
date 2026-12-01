"""
高頻度 bot (Bot.interval): 確定足ごとではなく、サーバー内のループ (tbf.server の run_fast) で interval 秒ごとに戦略を呼ぶ。

毎分 tick (runner.tick / run_bot) とは別の経路。監視・リスク停止・発注・保存は runner のものをそのまま使う。
違うのは 3 つ:
  - 足とファンディングは確定足が変わったときだけ取り直す (毎回取ると取得元の流量制限を踏む)
  - DB に書くのは必要なときだけ (監視の 1 行は毎回。口座は約定か state の変化があったとき。equity 点は足 1 本に 1 点)
  - 同じエラーの記録・通知は 60 秒に 1 回まで (毎秒落ちると events と Webhook が溢れる)

気配 (Decision.quotes。paper だけ): 戦略が返した気配は「次に戦略が呼ばれるまで板に置いておきたい指値の全体」。
  - 置いてある指値は買いと売りを別々の注文としてプロセス内 (FastState.resting) に持つ。DB には書かない
  - 毎回、戦略を呼ぶ前に、いまの値段 (中値) が指値を through_bps 突き抜けていたら指値の値段でメイカー約定
    (回と回の間のひげは見えないので、約定は少なめに出る)
  - 前の回と同じ (値段, notional, through_bps) の側は置いたまま。変わった側は取り消して置き直し。
    置くときに、いまの値段がすでに指値を越えていたら置けない (post-only の拒否)
  - 「戦略が呼ばれて気配を返した回」以外 (停止・清算・リスク停止・値段が取れない・足が無い・戦略の例外・
    再起動・読み直し) では残さない。消えたものは取り消された扱い (約定しない = 安全側)
"""

from __future__ import annotations

import json
import traceback
from dataclasses import dataclass, field
from typing import Optional, Sequence

from tbf.core.bot import Bot, Quote
from tbf.core.portfolio import (
    Portfolio,
    apply_fill,
    equity,
    limit_pierced,
    liquidate_venue,
    liquidated_venues,
    post_only_rejected,
    settle_funding,
    simulate_fill,
)
from tbf.core.risk import check_risk, next_consecutive_losses
from tbf.core.step import run_step, utc_day
from tbf.core.types import TIMEFRAME_MS, Candle, Fill, FundingPoint
from tbf.worker.runner import FUNDING_WINDOW_MS, Runtime, fetch_prices, halt, rebalance, save

# 同じエラーを知らせる間隔
ERROR_NOTIFY_MS = 60_000
# 足の取り直しに失敗したあと、次に試すまでの間隔。失敗の多くは流量制限 (429) なので、毎秒叩き直すと悪化する
REFRESH_RETRY_MS = 10_000
# 足の境目の直後は、取得元がまだ確定足を返さないことがある。取れた足の最後が直近の確定足でなければ、
# この間隔で取り直す (足が確定して TOPUP_GRACE_MS を過ぎたら諦める: その足に約定が無く、足そのものが無い銘柄もある)。
# 取り直さないと、足の鮮度を見る戦略 (x2_multicoin_fast など) は次の足まで丸ごと黙る
TOPUP_RETRY_MS = 5_000
TOPUP_GRACE_MS = 30_000


@dataclass(frozen=True)
class Resting:
    """板に置いてある指値 1 本 (paper)。買いと売りは別々の注文"""

    price: float
    # 約定代金 (USD)。数量は notional / price
    notional: float
    through_bps: float


# (別名, "buy" | "sell") -> 置いてある指値
RestingOrders = dict[tuple[str, str], Resting]


@dataclass
class FastState:
    """高頻度 bot 1 つ分の、プロセス内だけの記憶 (再起動・リロードで消えてよいもの)"""

    # bars / funding を取ったときの確定足 (開始時刻 ms)。None = まだ取れていない
    candle: Optional[int] = None
    bars: dict[str, list[Candle]] = field(default_factory=dict)
    funding: dict[str, list[FundingPoint]] = field(default_factory=dict)
    # 取り直しに失敗したとき、次に試してよい時刻 (ms)
    retry_at: int = 0
    # 取れた足に直近の確定足がまだ入っていなかったとき、足だけ取り直す時刻 (ms)。0 = 取り直さない
    topup_at: int = 0
    # エラーの文面 -> 最後に知らせた時刻 (ms)
    notified: dict[str, int] = field(default_factory=dict)
    # 置いてある気配 (paper)。「戦略が呼ばれて気配を返した回」の終わりにだけ入る。DB には書かない
    resting: RestingOrders = field(default_factory=dict)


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
    by_venue = await fetch_prices(bots, rt)
    for bot in bots:
        try:
            prices = {}
            for alias, inst in bot.instruments.items():
                px = by_venue.get(inst.price_venue, {}).get(inst.price_symbol)
                if not px or px <= 0:
                    # 値段が見えない回は約定も post-only も判定できない。置いてある指値は取り消した扱いにする
                    cache.setdefault(bot.id, FastState()).resting.clear()
                    raise RuntimeError(f"no price for {inst}")
                prices[alias] = px
            await run_fast_bot(bot, prices, rt, cache)
        except Exception as e:  # noqa: BLE001  1 つの bot の失敗で他を止めない
            errors += 1
            msg = f"{bot.id}: {type(e).__name__}: {e}"
            if should_notify(cache.setdefault(bot.id, FastState()), msg, rt.now):
                print(msg, traceback.format_exc())
                await rt.store.add_event(bot.id, "error", msg, rt.now)
                await rt.notifier.send(f":warning: error {msg}")
    return errors


async def fetch_bars(bot: Bot, rt: Runtime) -> dict[str, list[Candle]]:
    bars = {}
    for alias, inst in bot.instruments.items():
        bars[alias] = await rt.markets[inst.price_venue].recent(inst.price_symbol, bot.timeframe, bot.lookback, rt.now)
    return bars


async def fetch_candle_data(
    bot: Bot, last_funding: int, rt: Runtime
) -> tuple[dict[str, list[Candle]], dict[str, list[FundingPoint]]]:
    """戦略に渡す足とファンディング履歴を取る。口座には触らない (途中で落ちても何も変えない)。
    足を先に取る: 流量制限で落ちるのはたいてい足なので、落ちる回にファンディングまで叩かない"""
    now, tf = rt.now, TIMEFRAME_MS[bot.timeframe]
    bars = await fetch_bars(bot, rt)
    funding = {}
    for alias, inst in bot.instruments.items():
        if inst.is_perp:
            since = min(last_funding, now - max(bot.lookback * tf, FUNDING_WINDOW_MS))
            funding[alias] = await rt.markets[inst.price_venue].funding(inst.price_symbol, since, now)
    return bars, funding


def fill_resting(bot: Bot, pf: Portfolio, resting: RestingOrders, prices: dict[str, float], now: int) -> list[Fill]:
    """置いてある指値を、いまの値段と突き合わせて約定させる。約定を pf に反映し、約定した注文を resting から消す。

    足ごとの版 (portfolio.quote_fills) と同じ判定で、足の安値・高値の代わりに「この回の値段 1 点」を使う。
    銘柄ごとに買いを先に見る。約定は指値の値段・メイカー料率。
    """
    out: list[Fill] = []
    for alias, inst in bot.instruments.items():
        for side in ("buy", "sell"):
            o = resting.get((alias, side))
            px = prices[alias]
            if o is None or not limit_pierced(side, o.price, o.through_bps, px, px):  # type: ignore[arg-type]
                continue
            f = simulate_fill(alias, side, o.notional / o.price, o.price, now, inst.fees, "limit")  # type: ignore[arg-type]
            out.append(apply_fill(pf, inst, f))
            del resting[(alias, side)]
    return out


def place_quotes(resting: RestingOrders, quotes: dict[str, Quote], prices: dict[str, float]) -> RestingOrders:
    """戦略が返した気配に合わせて、置いてある指値を作り直したものを返す。

    - 前と同じ (値段, notional, through_bps) の側は置いたまま (post-only の判定はやり直さない)
    - 変わった側・新しい側は置き直し。いまの値段がすでに指値を越えていたら置けない (無い扱い)
    - 気配に無い銘柄・側は取り消し
    """
    out: RestingOrders = {}
    for alias, q in quotes.items():
        for side, px in (("buy", q.bid), ("sell", q.ask)):
            if px is None:
                continue
            want = Resting(px, q.notional, q.through_bps)
            if resting.get((alias, side)) == want or not post_only_rejected(side, px, prices[alias]):  # type: ignore[arg-type]
                out[(alias, side)] = want
    return out


def topup_time(bars: dict[str, list[Candle]], latest_closed: int, tf: int, now: int) -> int:
    """取れた足に直近の確定足 (latest_closed) が入っていない銘柄があれば、次に足を取り直す時刻。そろっていれば 0"""
    complete = all(cs and cs[-1].time >= latest_closed for cs in bars.values())
    if complete or now + TOPUP_RETRY_MS > latest_closed + tf + TOPUP_GRACE_MS:
        return 0
    return now + TOPUP_RETRY_MS


async def run_fast_bot(bot: Bot, prices: dict[str, float], rt: Runtime, cache: FastCache) -> None:
    store, now = rt.store, rt.now
    st = cache.setdefault(bot.id, FastState())
    # 置いてある指値は、いったん全部取り出す。戻すのは「戦略が呼ばれて気配を返し、保存まで通った回」だけ。
    # 途中の return (停止・清算・リスク停止・足が無い) や例外では戻らない = 取り消された扱いになる
    resting, st.resting = st.resting, {}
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

    breach = check_risk(
        bot.risk,
        equity=eq,
        peak_equity=row.peak_equity,
        day_start_equity=row.day_start_equity,
        consecutive_losses=row.consecutive_losses,
    )
    if breach:
        await halt(bot, f"risk: {breach}", bot.risk.flatten_on_halt, prices, rt)
        return

    # --- 足とファンディング (確定足が変わったときだけ取り直す) ---
    tf = TIMEFRAME_MS[bot.timeframe]
    latest_closed = now // tf * tf - tf
    refresh_error: Optional[Exception] = None
    if st.candle != latest_closed and now >= st.retry_at:
        if row.last_funding == 0:
            row.last_funding = now
        try:
            bars, funding = await fetch_candle_data(bot, row.last_funding, rt)
        except Exception as e:  # noqa: BLE001  古い足のまま続け、最後にエラーとして上げる
            refresh_error = e
            st.retry_at = now + REFRESH_RETRY_MS
        else:
            st.candle, st.bars, st.funding, st.retry_at = latest_closed, bars, funding, 0
            st.topup_at = topup_time(bars, latest_closed, tf, now)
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
            short = [a for a, cs in bars.items() if len(cs) < bot.lookback]
            if short:
                await store.add_event(bot.id, "warn", f"not enough candles for {short}", now)

    elif st.candle == latest_closed and st.topup_at and now >= st.topup_at:
        # 足だけ取り直す。ファンディングの受け払い・equity 点はこの足ではもう済んでいるので触らない。
        # 失敗しても騒がない (手元の足で続け、次の間隔でまた試す)
        try:
            st.bars = await fetch_bars(bot, rt)
        except Exception:  # noqa: BLE001
            pass
        st.topup_at = topup_time(st.bars, latest_closed, tf, now)

    # 上の取得 (通信) を待つ間に、手動の停止・手仕舞い (HTTP。回の順番待ちの外で動く) が入ったかもしれない。
    # 入っていたら、この回は何もしない (置いてある指値は冒頭で取り出したまま戻らないので、消える)。
    # 見ないと「止めたのに、この回の約定で持ち高が残る」「口座に無い約定が fills に残る」が起きる
    cur = await store.get(bot.id)
    if cur is None or cur.status != "running" or cur.account_version != row.account_version:
        return

    # --- 戦略 (毎回) ---
    ready = st.candle is not None and all(len(st.bars.get(a, [])) >= bot.lookback for a in bot.instruments)
    if ready:
        before = row.strategy_state
        state = json.loads(before)
        # 置いてある指値の約定。口座 (pf) には先に反映するが、DB への記録は戦略が通ってから。
        # 戦略が例外を出したら pf は保存されず、指値も戻らないので、この回の約定は無かったことになる
        # (次の回には指値が無いので、同じ約定を数え直すこともない)
        quote_filled = fill_resting(bot, pf, resting, prices, now)
        step = run_step(bot, now, st.bars, st.funding, pf, prices, state, rt.mode, quote_filled)  # type: ignore[arg-type]
        if step.quotes is not None and rt.mode != "paper":
            # 本番で板に指値を置く・取り消す・約定を照合する仕組みはまだ無い。黙って何もしないより落とす
            raise RuntimeError("気配 (Decision.quotes) の本番発注は未実装です。deploy から live を外してください")
        row.strategy_state = json.dumps(state)
        for f in quote_filled:
            row.consecutive_losses = next_consecutive_losses(row.consecutive_losses, f)

        async def record_quote_fills() -> None:
            for f in quote_filled:
                await store.add_fill(bot.id, f, None, "quote")
            if rt.notify_fills:
                for f in quote_filled:
                    pnl = f" pnl {f.realized_pnl:.2f}" if f.reduce else ""
                    await rt.notifier.send(f"{bot.id} {f.side} {f.qty:.8g} {bot.instruments[f.instrument]} @ {f.price:.6g}{pnl} (quote)")

        if step.targets is not None:
            await record_quote_fills()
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
        elif quote_filled or row.strategy_state != before:
            # 約定も state の変化も無い回は DB に書かない。
            # 口座を先に保存し、通ってから約定を記録する (口座に無い約定を fills に残さない)。
            # 保存できなかった回 (save がエラーを記録する) は、約定は無かったことにし、指値も戻さない
            version = row.account_version
            await save(bot, row, pf, prices, None, rt)
            if row.account_version == version:
                return
            await record_quote_fills()
        if step.quotes is not None:
            # 気配を出す戦略は持ち高を自分で管理する (rebalance はしない)。次の回まで置く
            st.resting = place_quotes(resting, step.quotes, prices)

    if refresh_error is not None:
        stale = "古い足のまま続けます" if st.candle is not None else "足が無いので戦略は呼んでいません"
        raise RuntimeError(f"足の取り直しに失敗 ({stale}): {type(refresh_error).__name__}: {refresh_error}") from refresh_error
