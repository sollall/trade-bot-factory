from __future__ import annotations

import json
import time
import traceback
from dataclasses import dataclass, replace
from typing import Callable, Mapping, Optional, Sequence

from tbf.core.bot import Bot, Quote, Targets
from tbf.core.execution import Order, Transfer, execute_targets
from tbf.core.metrics import compute_metrics
from tbf.core.portfolio import (
    Portfolio,
    apply_fill,
    effective_leverage,
    equity,
    liquidate_venue,
    liquidated_venues,
    quote_fills,
    settle_funding,
    simulate_fill,
)
from tbf.core.risk import check_risk, next_consecutive_losses, resume_delay_ms
from tbf.core.step import run_step, utc_day
from tbf.core.types import HOUR, TIMEFRAME_MS, Candle, EquityPoint, Fill
from tbf.market import VenueMarket
from tbf.market.cache import per_tick_markets
from tbf.worker.brokers import Broker, OrderRequest
from tbf.worker.notify import Notifier
from tbf.worker.store import BotRow, ExecInfo, Store

# 戦略に渡すファンディング履歴の最短期間
FUNDING_WINDOW_MS = 7 * 24 * HOUR
# 置いてある気配 (Decision.quotes) を strategy_state に残すときのキー。戦略には見せない
QUOTES_KEY = "_quotes"


class CandleRetry(RuntimeError):
    """足 (またはファンディング) が取れなかったが、まだ同じ足をやり直す余裕がある

    取得元が 429 を返すことは避けられない (Cloudflare の出口IPは他の利用者と共有)。
    足の処理権を取ったまま落ちると、その足の戦略判断が**永久に飛ぶ**ので、権利を戻して
    次の tick (1 分後) でやり直す。判断は最大 1 分遅れるだけで、失われない。
    すでに 1 本ぶん取り逃しているときは普通のエラーとして扱う (黙って遅れ続けないため)。
    """


@dataclass
class Runtime:
    mode: str  # paper | live
    store: Store
    markets: Mapping[str, VenueMarket]
    broker: Broker
    notifier: Notifier
    now: int
    notify_fills: bool = True
    # 実時間 (ms)。now は cron の予定時刻なので、遅れの計測にはこちらを使う
    clock: Callable[[], int] = lambda: int(time.time() * 1000)


def bots_for_mode(bots: Sequence[Bot], mode: str) -> list[Bot]:
    return [b for b in bots if mode in b.deploy]


async def fetch_prices(bots: Sequence[Bot], rt: Runtime) -> dict[str, dict[str, float]]:
    """価格データの取得元ごとにまとめて現在価格を取る。{price_venue: {price_symbol: price}}"""
    want: dict[str, set[str]] = {}
    for b in bots:
        for inst in b.instruments.values():
            want.setdefault(inst.price_venue, set()).add(inst.price_symbol)
    out: dict[str, dict[str, float]] = {}
    for venue, symbols in want.items():
        try:
            out[venue] = await rt.markets[venue].prices(sorted(symbols))
        except Exception as e:  # noqa: BLE001  その取引所の bot だけエラーにする
            print(f"prices {venue} failed: {e}")
            out[venue] = {}
    return out


async def tick(bots: Sequence[Bot], rt: Runtime) -> int:
    """cron 1 回分。全 bot を監視し、新しい確定足があれば戦略を実行する。エラーになった bot 数を返す"""
    if not bots:
        return 0
    errors = 0
    # 同じ銘柄・同じ足を見ている bot が同じリクエストを重ねて投げないようにする。
    # 確定足の tick でこれが流量制限 (429) の原因になっていた (TRA-81)
    rt = replace(rt, markets=per_tick_markets(rt.markets, bots))
    by_venue = await fetch_prices(bots, rt)
    for bot in bots:
        try:
            prices = {}
            for alias, inst in bot.instruments.items():
                px = by_venue.get(inst.price_venue, {}).get(inst.price_symbol)
                if not px or px <= 0:
                    raise RuntimeError(f"no price for {inst}")
                prices[alias] = px
            await run_bot(bot, prices, rt)
        except CandleRetry as e:
            # 取り逃しではないのでエラーには数えない (次の tick で同じ足をやり直す)
            msg = f"{bot.id}: 足が取れなかったので次の tick で取り直します: {e}"
            print(msg)
            await rt.store.add_event(bot.id, "warn", msg, rt.now)
        except Exception as e:  # noqa: BLE001  1 つの bot の失敗で他を止めない
            errors += 1
            msg = f"{bot.id}: {type(e).__name__}: {e}"
            print(msg, traceback.format_exc())
            await rt.store.add_event(bot.id, "error", msg, rt.now)
            await rt.notifier.send(f":warning: error {msg}")
    return errors


async def run_bot(bot: Bot, prices: dict[str, float], rt: Runtime) -> None:
    store, now = rt.store, rt.now
    row = await store.get_or_init(bot, now)
    pf = row.load_portfolio(bot)

    # --- 監視 (毎 tick) ---
    eq = equity(pf, bot.instruments, prices)
    day = utc_day(now)
    if row.day != day:
        row.day, row.day_start_equity = day, eq
    row.peak_equity = max(row.peak_equity, eq)
    row.last_prices = json.dumps(prices)
    row.updated_at = now
    await store.save_monitor(row)
    if row.status != "running":
        await auto_resume(bot, row, eq, rt)  # 再開しても、動き出すのは次の tick から
        return

    # ペーパーでは清算も再現する (本番は取引所が執行する)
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

    # --- 戦略 (新しい確定足ごと) ---
    tf = TIMEFRAME_MS[bot.timeframe]
    latest_closed = now // tf * tf - tf
    claimed_from = row.last_candle
    if latest_closed <= claimed_from or not await store.claim_candle(bot.id, latest_closed):
        return
    row = await store.get(bot.id)  # type: ignore[assignment]
    assert row is not None
    pf = row.load_portfolio(bot)

    # 発注の前に落ちたら足の処理権を戻す。戻さないとこの足の判断が永久に飛ぶ (CandleRetry)
    try:
        # ファンディングの受け払いと、戦略に渡す履歴
        perps = [a for a, i in bot.instruments.items() if i.is_perp]
        funding = {}
        if row.last_funding == 0:
            row.last_funding = now
        for alias in perps:
            inst = bot.instruments[alias]
            since = min(row.last_funding, now - max(bot.lookback * tf, FUNDING_WINDOW_MS))
            hist = await rt.markets[inst.price_venue].funding(inst.price_symbol, since, now)
            funding[alias] = hist
            for f in hist:
                if f.time > row.last_funding:
                    settle_funding(pf, inst, alias, f.rate, prices[alias] / (1 + f.premium))
        if perps:
            row.last_funding = max([row.last_funding] + [f.time for fs in funding.values() for f in fs])

        bars = {}
        for alias, inst in bot.instruments.items():
            bars[alias] = await rt.markets[inst.price_venue].recent(inst.price_symbol, bot.timeframe, bot.lookback, now)
    except Exception as e:
        # まだ一度も動いていない bot (last_candle = 0) は「ひとつ前の足までは済み」として戻す。
        # そうしないと取り逃しが始まった時点が分からず、いつまでも warn のままになる
        retry_to = claimed_from if claimed_from > 0 else latest_closed - tf
        await store.release_candle(bot.id, retry_to, latest_closed)
        # すでに 1 本ぶん取り逃しているなら、黙って遅れ続けないよう普通のエラーにする
        if retry_to < latest_closed - tf:
            raise
        raise CandleRetry(f"{type(e).__name__}: {e}") from e

    short = [a for a, cs in bars.items() if len(cs) < bot.lookback]
    if short:
        await store.add_event(bot.id, "warn", f"not enough candles for {short}", now)
        await save(bot, row, pf, prices, latest_closed, rt)
        return

    state = json.loads(row.strategy_state)
    # 前の足で出した気配を、いま確定した足と突き合わせて約定させる (バックテストと同じ判定)。
    # 口座 (pf) には先に反映するが、DB への記録は戦略が通ってから (途中で落ちたら何も残さない)
    quote_filled = settle_quotes(bot, pf, state.pop(QUOTES_KEY, None), bars, latest_closed, now)
    signals = await store.pending_signals(bot.id)
    step = run_step(bot, latest_closed + tf, bars, funding, pf, prices, state, rt.mode, quote_filled, signals)  # type: ignore[arg-type]
    if signals:
        # 渡すのは 1 回だけ (発注が落ちても渡し直さない)
        await store.consume_signals(bot.id, signals[-1]["id"], now)
    targets, reason = step.targets, step.reason
    if step.quotes is not None:
        if rt.mode != "paper":
            # 本番で板に指値を置く・取り消す・約定を照合する仕組みはまだ無い。黙って何もしないより落とす
            raise RuntimeError("気配 (Decision.quotes) の本番発注は未実装です。deploy から live を外してください")
        # 次の足 (latest_closed + tf から 1 本) のあいだ置く
        state[QUOTES_KEY] = {
            "bar": latest_closed + tf,
            "quotes": {a: [q.bid, q.ask, q.notional, q.through_bps] for a, q in step.quotes.items()},
        }
    row.strategy_state = json.dumps(state)
    for f in quote_filled:
        await store.add_fill(bot.id, f, None, "quote")
        row.consecutive_losses = next_consecutive_losses(row.consecutive_losses, f)
        if rt.notify_fills:
            pnl = f" pnl {f.realized_pnl:.2f}" if f.reduce else ""
            await rt.notifier.send(f"{bot.id} {f.side} {f.qty:.8g} {bot.instruments[f.instrument]} @ {f.price:.6g}{pnl} (quote)")
    if step.quotes is not None:
        # 気配を出す戦略は持ち高を自分で管理する (下のレバレッジの配分し直しは目標比率の戦略のもの)
        await save(bot, row, pf, prices, latest_closed, rt)
        return
    if targets is None:
        # 戦略が「現状維持」でも、先物口座のレバレッジが目標から外れたら配分し直す
        for venue in {bot.instruments[a].venue for a in pf.holdings if bot.instruments[a].is_perp}:
            lev = effective_leverage(pf, bot.instruments, prices, venue)
            if lev > bot.leverage * bot.rebalance_band or lev < bot.leverage / bot.rebalance_band:
                targets = json.loads(row.targets) if row.targets else None
                reason = f"rebalance: {venue} leverage {lev:.2f}"
                break
    if targets is not None:
        bench = {a: cs[-1].close for a, cs in bars.items() if cs}
        await rebalance(bot, row, pf, prices, targets, reason, rt, candle=latest_closed, bench=bench)
        return
    await save(bot, row, pf, prices, latest_closed, rt)


def settle_quotes(
    bot: Bot, pf: Portfolio, resting: Optional[dict], bars: Mapping[str, Sequence[Candle]], candle: int, now: int
) -> list[Fill]:
    """置いてあった気配を足 candle と突き合わせ、約定を pf に反映して返す (paper)。

    気配は「出した次の足 1 本」だけ有効。cron が足を飛ばした・停止していた等で足が合わなければ、
    約定させずに捨てる (板に残っていなかったものとして扱う)。
    """
    if not resting or resting.get("bar") != candle:
        return []
    out: list[Fill] = []
    for alias, (bid, ask, notional, through) in resting.get("quotes", {}).items():
        inst = bot.instruments.get(alias)
        bar = next((c for c in reversed(bars.get(alias, [])) if c.time == candle), None)
        if inst is None or bar is None:
            continue
        fills, _posted, _rejected = quote_fills(alias, Quote(bid, ask, notional, through), bar, now, inst.fees)  # type: ignore[arg-type]
        out += [apply_fill(pf, inst, f) for f in fills]
    return out


async def rebalance(
    bot: Bot,
    row: BotRow,
    pf: Portfolio,
    prices: dict[str, float],
    targets: Targets,
    reason: Optional[str],
    rt: Runtime,
    candle: Optional[int] = None,
    bench: Optional[Mapping[str, float]] = None,
) -> None:
    """目標まで売買して保存する。bench (銘柄ごとの判断時の終値) があれば約定の遅れとバックテストとの差を記録する"""
    was_flat = not pf.holdings
    seq = [0]
    order_ids: list[Optional[str]] = []
    sent_at: list[int] = []

    async def fill_fn(o: Order) -> Optional[Fill]:
        seq[0] += 1
        sent_at.append(rt.clock())
        res = await rt.broker.execute(
            OrderRequest(
                bot_id=bot.id,
                alias=o.alias,
                instrument=bot.instruments[o.alias],
                side=o.side,
                qty=o.qty,
                ref_price=o.ref_price,
                client_order_id=client_order_id(bot.id, candle if candle is not None else rt.now, seq[0]),
                now=rt.now,
                # 指値は戦略が判断に使った終値に置く (バックテストと同じ置き方)
                limit_price=(bench or {}).get(o.alias),
            )
        )
        if res is None:
            return None
        order_ids.append(res.order_id)
        return res.fill

    async def on_fill(f: Fill) -> None:
        ex = None
        if candle is not None and bench and bench.get(f.instrument) and sent_at:
            ex = execution_info(bot, f, bench[f.instrument], sent_at[-1] - (candle + TIMEFRAME_MS[bot.timeframe]))
        await rt.store.add_fill(bot.id, f, order_ids[-1] if order_ids else None, reason, ex)

    async def transfer_fn(t: Transfer) -> bool:
        if rt.mode == "paper":
            await rt.store.add_event(bot.id, "info", f"transfer {t.amount:.2f} {t.src} -> {t.dst}", rt.now)
            return True
        # 本番の取引所間送金は自動化しない (出金権限のある鍵を置かないため)
        msg = f"{bot.id}: {t.src} から {t.dst} へ {t.amount:.2f} USD の資金移動が必要です (手動)"
        await rt.store.add_event(bot.id, "warn", msg, rt.now)
        await rt.notifier.send(f":money_with_wings: {msg}")
        return False

    try:
        rep = await execute_targets(bot, pf, prices, targets, fill_fn, transfer_fn, on_fill)
    except Exception:
        # 途中まで約定した分は口座に反映済みなので、保存してから失敗を伝える
        await save(bot, row, pf, prices, None, rt)
        raise
    for f in rep.fills:
        row.consecutive_losses = next_consecutive_losses(row.consecutive_losses, f)
        if rt.notify_fills:
            pnl = f" pnl {f.realized_pnl:.2f}" if f.reduce else ""
            why = f" ({reason})" if reason else ""
            await rt.notifier.send(
                f"{bot.id} {f.side} {f.qty:.8g} {bot.instruments[f.instrument]} @ {f.price:.6g}{pnl}{why}"
            )
    for s in rep.skipped:
        await rt.store.add_event(bot.id, "info", f"skipped {s}", rt.now)
    if was_flat and pf.holdings:
        await rt.store.add_event(bot.id, "info", f"enter ({reason or ''})", rt.now)
    elif not was_flat and not pf.holdings:
        await rt.store.add_event(bot.id, "info", f"exit ({reason or ''})", rt.now)
    row.targets = json.dumps(targets)
    await save(bot, row, pf, prices, candle, rt)


async def save(bot: Bot, row: BotRow, pf: Portfolio, prices: dict[str, float], candle: Optional[int], rt: Runtime) -> None:
    row.set_portfolio(pf)
    row.updated_at = rt.now
    if not await rt.store.save_account(row):
        msg = f"{bot.id}: 口座が同時に更新されたため保存できませんでした。持ち高を確認してください"
        await rt.store.add_event(bot.id, "error", msg, rt.now)
        await rt.notifier.send(f":warning: {msg}")
        return
    if candle is not None:
        await rt.store.add_equity(bot.id, EquityPoint(candle + TIMEFRAME_MS[bot.timeframe], equity(pf, bot.instruments, prices)))


async def halt_on_risk(bot: Bot, row: BotRow, eq: float, prices: dict[str, float], rt: Runtime) -> bool:
    """risk の上限を超えていたら停止して True。halt_in_paper=False の bot は paper では止めない"""
    if rt.mode == "paper" and not bot.risk.halt_in_paper:
        return False
    breach = check_risk(
        bot.risk,
        equity=eq,
        peak_equity=row.peak_equity,
        day_start_equity=row.day_start_equity,
        consecutive_losses=row.consecutive_losses,
    )
    if not breach:
        return False
    delay = resume_delay_ms(bot.risk, breach, row.auto_resumes)
    reason = f"risk: {breach}"
    if delay is None and resume_delay_ms(bot.risk, breach) is not None:
        reason += f" (auto resume used up: {row.auto_resumes}/{bot.risk.daily_loss_max_resumes})"
    await halt(bot, reason, bot.risk.flatten_on_halt, prices, rt, None if delay is None else rt.now + delay, only_if_running=True)
    return True


async def auto_resume(bot: Bot, row: BotRow, eq: float, rt: Runtime) -> bool:
    """停止中の bot の再開時刻 (resume_at) が来ていたら再開する"""
    if row.status != "halted" or row.resume_at is None or rt.now < row.resume_at:
        return False
    if bot.risk.daily_loss_resume_hours is None:
        # 予定を書いた後に、設定から自動の再開が外された。今の設定に従って止まったままにする
        await rt.store.set_status(bot.id, "halted", row.halt_reason)
        await rt.store.add_event(bot.id, "warn", "自動の再開が設定から外れたので、予定を取り消しました", rt.now)
        return False
    if row.load_portfolio(bot).holdings:
        # 持ち高が残っている (手仕舞いが途中で切れた・保存に失敗した など)。再開せず、人間に任せる
        await rt.store.set_status(bot.id, "halted", row.halt_reason)
        msg = f"{bot.id}: 持ち高が残っているので自動では再開しません。確認して手動で再開してください"
        await rt.store.add_event(bot.id, "warn", msg, rt.now)
        await rt.notifier.send(f":warning: {msg}")
        return False
    if not await rt.store.auto_resume(bot.id, row.resume_at, eq, rt.now):
        return False
    await rt.store.add_event(bot.id, "info", f"resumed automatically (was: {row.halt_reason})", rt.now)
    await rt.notifier.send(f":arrow_forward: {bot.id} resumed automatically (was: {row.halt_reason})")
    return True


def _utc(ms: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000))


async def halt(
    bot: Bot,
    reason: str,
    flatten: bool,
    prices: dict[str, float],
    rt: Runtime,
    resume_at: Optional[int] = None,
    only_if_running: bool = False,
) -> None:
    """bot を停止する。flatten なら全ポジションを成行で手仕舞う。
    resume_at を渡すと、その時刻に自動で再開する。ただし持ち高が残ったら予定しない
    (予定を書くのは手仕舞いが済んでから。途中で落ちても「止まったまま」の側に倒れる)。
    only_if_running (リスクの停止): 先に手動で止められていたら何もしない。手動の停止を書き換えない"""
    store, now = rt.store, rt.now
    if only_if_running:
        if not await store.halt_if_running(bot.id, reason):
            return
    else:
        await store.set_status(bot.id, "halted", reason)
    await store.add_event(bot.id, "warn", f"halted: {reason}", now)
    msg = f":octagonal_sign: {bot.id} halted — {reason}"
    row = await store.get(bot.id)
    # 置いてある気配は取り消す。残すと、同じ足のうちに再開したとき「止まっていた間の気配」が約定してしまう
    cleared = False
    if row and QUOTES_KEY in row.strategy_state:
        st = json.loads(row.strategy_state)
        cleared = st.pop(QUOTES_KEY, None) is not None
        row.strategy_state = json.dumps(st)
    if row and cleared and not (flatten and row.load_portfolio(bot).holdings):
        await store.save_account(row)  # 手仕舞いがあるときは下の rebalance が保存する
    if row and flatten:
        pf = row.load_portfolio(bot)
        if pf.holdings:
            if any(prices.get(a, 0) <= 0 for a in pf.holdings):
                msg += " — FLATTEN SKIPPED (no price), manual action required"
            else:
                try:
                    await rebalance(bot, row, pf, prices, {}, "halt", rt)
                    left = {a: p.qty for a, p in pf.holdings.items()}
                    msg += f" (positions partially closed: {left})" if left else " (positions closed)"
                except Exception as e:  # noqa: BLE001
                    await store.add_event(bot.id, "error", f"flatten failed: {e}", now)
                    msg += f" — FLATTEN FAILED, manual action required: {e}"
    if resume_at is not None:
        after = await store.get(bot.id)
        if after and after.load_portfolio(bot).holdings:
            msg += " — no auto resume (positions left)"
        elif await store.schedule_resume(bot.id, reason, resume_at):
            msg += f" — auto resume at {_utc(resume_at)}"
        else:
            msg += " — no auto resume (status changed meanwhile)"
    await rt.notifier.send(msg)


async def daily_report(bots: Sequence[Bot], rt: Runtime) -> None:
    """1 日 1 回の成績サマリ"""
    if not bots:
        return
    pct = lambda x: f"{x * 100:.2f}%"  # noqa: E731
    lines = [f":bar_chart: daily report ({utc_day(rt.now)})"]
    for bot in bots:
        row = await rt.store.get(bot.id)
        if not row:
            continue
        m = compute_metrics(await rt.store.equity(bot.id), await rt.store.fills(bot.id))
        eq = row.equity(bot)
        line = (
            f"• {bot.id} [{row.status}] equity {eq:.2f} ({pct(eq / bot.capital - 1)}) "
            f"maxDD {pct(m.max_drawdown)} trades {m.trades} win {pct(m.win_rate)} sharpe {m.sharpe:.2f}"
        )
        from tbf.worker.ops import EXECUTION_WINDOW_MS, execution_summary  # ops は store に依存するので遅延 import

        ex = execution_summary(await rt.store.execution_rows(rt.now - EXECUTION_WINDOW_MS, bot.id)).get(bot.id)
        if ex:
            line += f" | 30d: 発注まで avg {ex['delay_avg_sec']:.1f}s p95 {ex['delay_p95_sec']:.1f}s, 対バックテスト {ex['gap_bps']:+.1f}bps"
        lines.append(line)
    await rt.notifier.send("\n".join(lines))


def execution_info(bot: Bot, f: Fill, bench_price: float, delay_ms: int) -> ExecInfo:
    """バックテストなら bench_price (確定足の終値 ≒ 次の足の始値) に同じスリッページで約定していた。
    実際の約定価格との差が、Workers の遅れ (と本番の実際のスリッページ) のコスト"""
    expected = simulate_fill(f.instrument, f.side, f.qty, bench_price, f.time, bot.instruments[f.instrument].fees).price
    sign = 1 if f.side == "buy" else -1
    return ExecInfo(bench_price, delay_ms, sign * (f.price / expected - 1) * 10_000)


def client_order_id(bot_id: str, time_ms: int, seq: int) -> str:
    """Binance の newClientOrderId は 36 文字まで"""
    return f"{bot_id[:24]}-{_base36(time_ms // 1000)}{seq}"


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    s = ""
    while True:
        n, r = divmod(n, 36)
        s = digits[r] + s
        if n == 0:
            return s
