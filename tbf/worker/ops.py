"""運用のための読み取り専用の集計: ヘルスチェック・Prometheus メトリクス・管理外のポジション検出"""

from __future__ import annotations

import json
from dataclasses import asdict
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence

from tbf.core.bot import Bot
from tbf.core.types import TIMEFRAME_MS
from tbf.worker.store import BotRow

# cron は毎分。これより長く完了記録が更新されなければ止まっているとみなす
STALE_MS = 3 * 60_000
# 約定の質を集計する期間
EXECUTION_WINDOW_MS = 30 * 86_400_000


def execution_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    """bot ごとの約定の質。
    delay: 足の確定から発注までの秒数 / gap_bps: バックテストの約定価格との差 (約定代金で加重, + は不利) /
    gap_usd: その差を金額にしたもの (バックテストより何ドル不利だったか)"""
    by_bot: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_bot.setdefault(r["bot_id"], []).append(r)
    out = {}
    for bot_id, rs in by_bot.items():
        delays = sorted(float(r["delay_ms"]) / 1000 for r in rs)
        notional = [abs(float(r["qty"])) * float(r["bench_price"]) for r in rs]
        total = sum(notional)
        gap_usd = sum(float(r["gap_bps"]) / 10_000 * n for r, n in zip(rs, notional))
        out[bot_id] = {
            "fills": len(rs),
            "delay_avg_sec": round(sum(delays) / len(delays), 2),
            "delay_p95_sec": round(delays[min(len(delays) - 1, int(0.95 * len(delays)))], 2),
            "delay_max_sec": round(delays[-1], 2),
            "gap_bps": round(gap_usd / total * 10_000, 2) if total else 0.0,
            "gap_usd": round(gap_usd, 4),
            "notional_usd": round(total, 2),
        }
    return out


def open_positions(row: Mapping[str, Any]) -> dict[str, float]:
    """bot_state の 1 行から、0 でない持ち高 {別名: 数量} を取り出す (1 銘柄時代の列にも対応)"""
    raw = row.get("portfolio")
    if raw:
        pf = json.loads(raw) if isinstance(raw, str) else raw
        return {a: float(q) for a, (q, _p) in (pf.get("positions") or {}).items() if float(q) != 0}
    qty = float(row.get("qty") or 0)
    return {"(primary)": qty} if qty else {}


def unmanaged_positions(rows: Sequence[Mapping[str, Any]], managed_ids: Sequence[str]) -> dict[str, dict[str, float]]:
    """今のデプロイに含まれないのに持ち高が残っている bot。
    bot を消したり deploy から外したりすると、その bot の持ち高は誰も見ていない状態で取引所に残る"""
    managed = set(managed_ids)
    out = {}
    for r in rows:
        if r["bot_id"] in managed:
            continue
        pos = open_positions(r)
        if pos:
            out[r["bot_id"]] = pos
    return out


def unknown_instruments(rows: Sequence[Mapping[str, Any]], bots: Sequence[Bot]) -> dict[str, dict[str, float]]:
    """デプロイする bot の持ち高のうち、新しい定義の instruments にない別名 (別名の変更・銘柄の削除で取り残される)"""
    by_id = {b.id: b for b in bots}
    out = {}
    for r in rows:
        bot = by_id.get(r["bot_id"])
        if bot is None or not r.get("portfolio"):
            continue
        lost = {a: q for a, q in open_positions(r).items() if bot.instrument(a) is None}
        if lost:
            out[bot.id] = lost
    return out


def health(heartbeat: Optional[dict], now: int, bots: int, build: str) -> dict[str, Any]:
    if not heartbeat:
        return {"ok": False, "reason": "no tick recorded yet", "build": build, "bots": bots}
    age = now - int(heartbeat["time"])
    ok = age <= STALE_MS
    out = {
        "ok": ok,
        "build": build,
        "last_tick_build": heartbeat["build"],
        "last_tick": int(heartbeat["time"]),
        "age_sec": round(age / 1000, 1),
        "bots": bots,
        "last_tick_errors": int(heartbeat["errors"]),
        "last_tick_lag_sec": round(int(heartbeat.get("lag_ms") or 0) / 1000, 1),
    }
    if not ok:
        out["reason"] = f"last tick {age // 1000}s ago"
    return out


# ---- Prometheus text format ----


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class _Metrics:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.families: dict[str, tuple[str, list[str]]] = {}

    def add(self, name: str, help_: str, value: float, **labels: str) -> None:
        fam = self.families.setdefault(name, (help_, []))
        lab = {"mode": self.mode, **labels}
        ls = ",".join(f'{k}="{_esc(str(v))}"' for k, v in lab.items())
        fam[1].append(f"{name}{{{ls}}} {float(value):.10g}")

    def render(self) -> str:
        lines = []
        for name, (help_, samples) in self.families.items():
            lines += [f"# HELP {name} {help_}", f"# TYPE {name} gauge", *samples]
        return "\n".join(lines) + "\n"


SIGNAL_LIST = 30
SKIP_LIST = 20


def _signal_metrics(m: _Metrics, bots: Sequence[Bot], stats: Mapping[str, Mapping[str, int]], signals: Sequence[Mapping[str, Any]]) -> None:
    """外から届いた通知 (POST /api/signals/<bot id>)。届いたことのある bot だけ出す"""
    by_id = {b.id: b for b in bots}
    for bot_id, s in stats.items():
        if bot_id not in by_id:
            continue
        m.add("tbf_bot_signals_24h", "Signals received in the last 24h", s.get("recent", 0), bot=bot_id)
        if s.get("last"):
            m.add("tbf_bot_signal_last_timestamp_seconds", "Last signal received", s["last"] / 1000, bot=bot_id)
    for row in list(signals)[:SIGNAL_LIST]:
        bot = by_id.get(row["bot_id"])
        if bot is None:
            continue
        try:
            price = json.loads(row.get("payload") or "{}").get("price", "")
        except (ValueError, AttributeError):
            price = ""
        m.add(
            "tbf_signal_timestamp_seconds", "Recent signals (one series per signal)", int(row["time"]) / 1000,
            bot=bot.id, id=str(row["id"]), symbol=str(row["symbol"]), price=str(price)[:20],
            tradable="yes" if bot.instrument(row["symbol"]) else "no",
            delivered="yes" if row.get("consumed_at") else "no",
        )


FILL_LIST = 30


def _num(v: Any) -> str:
    try:
        return f"{float(v):.10g}"
    except (TypeError, ValueError):
        return ""


def _fill_metrics(m: _Metrics, bots: Sequence[Bot], fills: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
    """約定の履歴 (bot ごとに直近 FILL_LIST 件)。Grafana の表用で、1 約定 = 1 系列、値は約定の時刻。
    数量や値段はラベルに入れる (表でしか使わない)"""
    for bot in bots:
        for row in list(fills.get(bot.id) or ())[-FILL_LIST:]:
            alias = row.get("instrument") or ""
            m.add(
                "tbf_fill_timestamp_seconds", "Recent fills (one series per fill)", int(row["time"]) / 1000,
                bot=bot.id, id=str(row["id"]), instrument=str(bot.instrument(alias) or alias),
                side=str(row["side"]), kind="close" if row.get("reduce") else "open",
                qty=_num(row["qty"]), price=_num(row["price"]), fee=_num(row["fee"]), pnl=_num(row["realized_pnl"]),
                reason=str(row.get("reason") or "")[:80],
            )


# ポジションの履歴。TRADE_FILLS 件の約定をさかのぼって組み立て、直近 TRADE_LIST 件を出す
TRADE_LIST = 30
TRADE_FILLS = 500


def _price(v: float) -> str:
    """有効 6 桁。小さい値段も 1.2e-05 ではなく 0.000012 と書く"""
    return format(Decimal(f"{v:.6g}"), "f")


def round_trips(rows: Sequence[Mapping[str, Any]], held: Optional[Mapping[str, float]] = None) -> tuple[list[dict], dict[str, dict]]:
    """約定 (古い順) を、建ててから 0 に戻るまでの 1 往復にまとめる。(終わったもの, 別名 -> まだ持っているもの)。

    値段は数量で加重した平均。pnl は往復の手数料を引いた後 (決済の realized_pnl には、建てたときの手数料が入っていない)。
    ファンディングは約定に残らないので入らない。清算も約定に残らないので、終わったものには出ない。
    held: いまの持ち高 {別名: 数量}。rows が途中からのとき (古い約定を切り捨てたとき) に渡すと、
    最初から持っていた分を逆算し、建てたところが見えない往復を捨てる"""
    signed = [(r.get("instrument") or "", float(r["qty"]) * (1 if r["side"] == "buy" else -1), r) for r in rows]
    qty: dict[str, float] = {}
    if held is not None:
        qty = {a: float(q) for a, q in held.items()}
        for alias, q, _ in signed:
            qty[alias] = qty.get(alias, 0.0) - q
    trades: dict[str, dict] = {}
    done = []
    for alias, q, r in signed:
        before = qty.get(alias, 0.0)
        eps = 1e-9 * max(abs(before), abs(q))
        if abs(before) <= eps:
            before = 0.0
        after = before + q
        if abs(after) <= eps:
            after = 0.0
        qty[alias] = after
        px, fee, t = float(r["price"]), float(r["fee"]), int(r["time"])
        closing = min(abs(q), abs(before)) if before * q < 0 else 0.0
        opening = abs(q) - closing if before * q < 0 else abs(q)
        opening = 0.0 if opening <= eps else opening
        trade = trades.get(alias)
        if closing and trade:
            trade["out_qty"] += closing
            trade["out_usd"] += closing * px
            trade["pnl"] += float(r["realized_pnl"])  # この約定の手数料は引いてある
            if after * before <= 0:
                done.append({**trade, "id": r["id"], "closed": t, "exit": trade["out_usd"] / trade["out_qty"]})
                del trades[alias]
        if opening and (before * after <= 0 or trade):
            if alias not in trades:
                trades[alias] = {"instrument": alias, "side": "long" if q > 0 else "short", "opened": t,
                                 "in_qty": 0.0, "in_usd": 0.0, "out_qty": 0.0, "out_usd": 0.0, "pnl": 0.0}
            trade = trades[alias]
            trade["in_qty"] += opening
            trade["in_usd"] += opening * px
            trade["pnl"] -= 0.0 if closing else fee  # ドテンの手数料は決済側の realized_pnl で引いてある
    for trade in (*done, *trades.values()):
        trade["entry"] = trade["in_usd"] / trade["in_qty"]
    return done, trades


def _trade_metrics(m: _Metrics, bot: Bot, row: Optional[BotRow], fills: Sequence[Mapping[str, Any]]) -> None:
    """いま持っているポジションと、終わったポジション (in と exit を 1 行に)。Grafana の表用"""
    holdings = {a: p for a, p in row.load_portfolio(bot).holdings.items() if p.qty} if row else {}
    # 約定が全部そろっていれば最初は何も持っていない。切り捨てがあるときだけ逆算する
    done, still = round_trips(fills, {a: p.qty for a, p in holdings.items()} if len(fills) >= TRADE_FILLS else None)
    for t in done[-TRADE_LIST:]:
        m.add(
            "tbf_trade_closed_timestamp_seconds", "Recent closed positions (one series per round trip)", t["closed"] / 1000,
            bot=bot.id, id=str(t["id"]), instrument=str(bot.instrument(t["instrument"]) or t["instrument"]), side=t["side"],
            opened_ms=str(t["opened"]), entry=_price(t["entry"]), exit=_price(t["exit"]), qty=_num(t["in_qty"]),
            pnl=_num(t["pnl"]), ret=_num(t["pnl"] / t["in_usd"]) if t["in_usd"] else "",
        )
    prices = row.prices() if row else {}
    for alias, pos in holdings.items():
        lab = {"bot": bot.id, "instrument": str(bot.instrument(alias) or alias)}
        side = "long" if pos.qty > 0 else "short"
        t = still.get(alias)
        if t and t["side"] == side:
            m.add(
                "tbf_bot_position_opened_timestamp_seconds", "When the open position was entered", t["opened"] / 1000,
                **lab, side=side, entry=_price(pos.avg_price),
            )
        px = prices.get(alias)
        if px and pos.avg_price:
            m.add("tbf_bot_position_price", "Last known price of the open position", px, **lab)
            m.add("tbf_bot_position_unrealized_usd", "Unrealized PnL before fees", pos.qty * (px - pos.avg_price), **lab)
            m.add(
                "tbf_bot_position_return_ratio", "Unrealized return on notional before fees",
                (px / pos.avg_price - 1) * (1 if pos.qty > 0 else -1), **lab,
            )


def watch_end(w: Mapping[str, Any], bar: Any, watch_days: Any) -> Optional[int]:
    """見張りが (買わずに) 終わる時刻 ms。数え方は bots/alt_pump_follow の strategy と同じ:
    点灯より後に始まった日足 (1 時間は大目に見る) を watch_days 本見終えた時。足が取れなくても watch_days + 2 日で終わる。
    bar は最後に見た日足の始まり (state["bar"])"""
    if not isinstance(watch_days, (int, float)):
        return None
    day, t = TIMEFRAME_MS["1d"], int(w["t"])
    start = -(-(t - TIMEFRAME_MS["1h"]) // day) * day  # 最初に数える足の始まり
    if isinstance(bar, (int, float)):
        start = max(start, int(bar) + day)  # 次に数える足の始まり
    return int(min(start + (watch_days - w.get("n", 0)) * day, t + (watch_days + 2) * day))


def _watch_metrics(m: _Metrics, bot: Bot, strategy_state: str) -> None:
    """通知を受けて動く bot (alt_pump_follow) が strategy_state に残す、見張り中の銘柄と買わなかった理由。
    約束ごと: state["watch"] = {銘柄: {"t": 点灯の時刻 ms, "n": 見た足の本数}}、
              state["skipped"] = [{"t": ms, "symbol": 銘柄, "why": 理由}, ...]。無い bot では何も出さない。
    見張りの終わりは params の watch_days がある bot だけ出す"""
    bot_id = bot.id
    try:
        state = json.loads(strategy_state or "{}")
    except ValueError:
        return
    if not isinstance(state, dict):
        return
    watch = state.get("watch")
    if isinstance(watch, dict):
        for symbol, w in watch.items():
            if isinstance(w, dict) and isinstance(w.get("t"), (int, float)):
                m.add(
                    "tbf_bot_watch_started_timestamp_seconds", "Symbols being watched after a signal", w["t"] / 1000,
                    bot=bot_id, symbol=str(symbol), bars=str(w.get("n", 0)),
                )
                end = watch_end(w, state.get("bar"), bot.params.get("watch_days"))
                if end is not None:
                    m.add(
                        "tbf_bot_watch_ends_timestamp_seconds", "When the watch ends if nothing is bought", end / 1000,
                        bot=bot_id, symbol=str(symbol), bars=str(w.get("n", 0)),
                    )
    skipped = state.get("skipped")
    if isinstance(skipped, list):
        seen = set()
        for s in reversed(skipped[-SKIP_LIST:]):
            if not isinstance(s, dict) or not isinstance(s.get("t"), (int, float)):
                continue
            key = (s.get("symbol"), s.get("why"), s["t"])
            if key in seen:
                continue
            seen.add(key)
            m.add(
                "tbf_bot_skip_timestamp_seconds", "Signals / watches that ended without a trade", s["t"] / 1000,
                bot=bot_id, symbol=str(s.get("symbol")), why=str(s.get("why")),
            )


def render_metrics(
    mode: str,
    build: str,
    now: int,
    bots: Sequence[Bot],
    rows: Sequence[BotRow],
    heartbeat: Optional[dict],
    errors_1h: Mapping[str, int],
    execution: Optional[Mapping[str, Mapping[str, float]]] = None,
    signal_stats: Optional[Mapping[str, Mapping[str, int]]] = None,
    signals: Sequence[Mapping[str, Any]] = (),
    fills: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> str:
    m = _Metrics(mode)
    m.add("tbf_build_info", "Deployed build (commit)", 1, build=build)
    m.add("tbf_bots", "Bots deployed to this worker", len(bots))
    if heartbeat:
        m.add("tbf_heartbeat_timestamp_seconds", "Last successful cron tick", int(heartbeat["time"]) / 1000)
        m.add("tbf_heartbeat_age_seconds", "Seconds since last successful cron tick", (now - int(heartbeat["time"])) / 1000)
        m.add("tbf_last_tick_errors", "Bots that errored in the last tick", int(heartbeat["errors"]))
        m.add("tbf_last_tick_duration_seconds", "Duration of the last tick", int(heartbeat["duration_ms"]) / 1000)
        m.add("tbf_last_tick_lag_seconds", "Delay from the scheduled cron time to the start of the last tick", int(heartbeat.get("lag_ms") or 0) / 1000)

    by_id = {r.bot_id: r for r in rows}
    for bot in bots:
        m.add("tbf_bot_info", "Strategy description (Bot.description)", 1, bot=bot.id, description=bot.description)
        r = by_id.get(bot.id)
        m.add("tbf_bot_errors_1h", "Error events in the last hour", errors_1h.get(bot.id, 0), bot=bot.id)
        ex = (execution or {}).get(bot.id)
        if ex:
            m.add("tbf_bot_exec_fills_30d", "Fills with execution-quality data (30d)", ex["fills"], bot=bot.id)
            for stat in ("avg", "p95", "max"):
                m.add("tbf_bot_exec_delay_seconds", "Candle close to order (30d)", ex[f"delay_{stat}_sec"], bot=bot.id, stat=stat)
            m.add("tbf_bot_exec_gap_bps", "Fill price vs backtest assumption, notional-weighted, + is worse (30d)", ex["gap_bps"], bot=bot.id)
            m.add("tbf_bot_exec_gap_usd_30d", "Cost vs backtest assumption in USD (30d)", ex["gap_usd"], bot=bot.id)
        if r is None:
            continue
        eq = r.equity(bot)
        m.add("tbf_bot_running", "1 if running, 0 if halted", 1 if r.status == "running" else 0, bot=bot.id)
        m.add("tbf_bot_capital_usd", "Allocated capital", bot.capital, bot=bot.id)
        m.add("tbf_bot_equity_usd", "Current equity at last known prices", eq, bot=bot.id)
        m.add("tbf_bot_peak_equity_usd", "Peak equity", r.peak_equity, bot=bot.id)
        m.add("tbf_bot_drawdown_ratio", "Drawdown from peak (0-1)", 1 - eq / r.peak_equity if r.peak_equity > 0 else 0, bot=bot.id)
        m.add("tbf_bot_return_ratio", "Return on capital", eq / bot.capital - 1 if bot.capital else 0, bot=bot.id)
        m.add(
            "tbf_bot_daily_return_ratio", "Return since UTC day start",
            eq / r.day_start_equity - 1 if r.day_start_equity > 0 else 0, bot=bot.id,
        )
        m.add("tbf_bot_consecutive_losses", "Consecutive losing closes", r.consecutive_losses, bot=bot.id)
        m.add("tbf_bot_updated_timestamp_seconds", "Last monitor update", r.updated_at / 1000, bot=bot.id)
        m.add("tbf_bot_timeframe_seconds", "Candle length", TIMEFRAME_MS[bot.timeframe] / 1000, bot=bot.id)
        if r.last_candle:
            m.add("tbf_bot_last_candle_timestamp_seconds", "Last candle the strategy evaluated", r.last_candle / 1000, bot=bot.id)
        for alias, pos in r.load_portfolio(bot).holdings.items():
            if pos.qty:
                m.add("tbf_bot_position_qty", "Position size", pos.qty, bot=bot.id, instrument=str(bot.instrument(alias) or alias))
        _watch_metrics(m, bot, r.strategy_state)

    _signal_metrics(m, bots, signal_stats or {}, signals)
    _fill_metrics(m, bots, fills or {})
    for bot in bots:
        _trade_metrics(m, bot, by_id.get(bot.id), (fills or {}).get(bot.id) or ())

    for bot_id, pos in unmanaged_positions([asdict(r) for r in rows], [b.id for b in bots]).items():
        for alias, qty in pos.items():
            m.add("tbf_unmanaged_position_qty", "Position left by a bot that is no longer deployed", qty, bot=bot_id, instrument=alias)
    return m.render()
