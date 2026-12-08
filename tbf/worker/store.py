from __future__ import annotations

import json
from dataclasses import dataclass, fields
from typing import Any, Optional

from tbf.core.bot import Bot
from tbf.core.portfolio import Portfolio, holding_value
from tbf.core.types import EquityPoint, Fill, Position
from tbf.worker.db import DB


@dataclass
class BotRow:
    bot_id: str
    strategy_state: str
    # 最後に戦略を評価した確定足の開始時刻 (ms)
    last_candle: int
    status: str  # running | halted
    halt_reason: Optional[str]
    peak_equity: float
    day: str
    day_start_equity: float
    consecutive_losses: int
    updated_at: int
    portfolio: Optional[str] = None
    targets: Optional[str] = None
    last_prices: Optional[str] = None
    last_funding: int = 0
    account_version: int = 0
    # 停止中に、この時刻 (ms) を過ぎたら自動で再開する。NULL = 人間が再開するまで止まったまま
    resume_at: Optional[int] = None
    # 人間が最後に再開してから、自動で再開した回数
    auto_resumes: int = 0
    # 1 銘柄時代の列 (portfolio が空のときの移行用)
    cash: float = 0.0
    qty: float = 0.0
    avg_price: float = 0.0

    def load_portfolio(self, bot: Bot) -> Portfolio:
        if self.portfolio:
            return Portfolio.from_json(json.loads(self.portfolio))
        pf = Portfolio.initial(self.cash, bot.instruments[bot.primary].venue)
        if self.qty:
            pf.holdings[bot.primary] = Position(self.qty, self.avg_price)
        return pf

    def set_portfolio(self, pf: Portfolio) -> None:
        self.portfolio = json.dumps(pf.to_json())

    def prices(self) -> dict[str, float]:
        return json.loads(self.last_prices) if self.last_prices else {}

    def equity(self, bot: Bot, prices: Optional[dict[str, float]] = None) -> float:
        """現在の資産評価額。価格が分からない銘柄は建値で評価する"""
        pf = self.load_portfolio(bot)
        px = {**self.prices(), **(prices or {})}
        total = pf.total_cash
        for alias, pos in pf.holdings.items():
            inst = bot.instruments.get(alias)
            if inst is not None:
                total += holding_value(inst, pos, px.get(alias, pos.avg_price))
        return total

    def to_dict(self) -> dict[str, Any]:
        d = {f.name: getattr(self, f.name) for f in fields(self)}
        for k in ("portfolio", "targets", "last_prices", "strategy_state"):
            if d.get(k):
                d[k] = json.loads(d[k])
        for k in ("cash", "qty", "avg_price"):
            d.pop(k)
        return d


@dataclass(frozen=True)
class ExecInfo:
    bench_price: float
    delay_ms: int
    gap_bps: float


_COLS = {f.name for f in fields(BotRow)}


def _row(d: dict) -> BotRow:
    return BotRow(**{k: v for k, v in d.items() if k in _COLS})


class Store:
    def __init__(self, db: DB) -> None:
        self.db = db

    async def get_or_init(self, bot: Bot, now: int) -> BotRow:
        pf = Portfolio.initial(bot.capital, bot.instruments[bot.primary].venue)
        await self.db.execute(
            "INSERT OR IGNORE INTO bot_state (bot_id, cash, peak_equity, day_start_equity, updated_at, portfolio) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (bot.id, bot.capital, bot.capital, bot.capital, now, json.dumps(pf.to_json())),
        )
        row = await self.get(bot.id)
        assert row is not None
        return row

    async def get(self, bot_id: str) -> Optional[BotRow]:
        rows = await self.db.query("SELECT * FROM bot_state WHERE bot_id = ?", (bot_id,))
        return _row(rows[0]) if rows else None

    async def claim_candle(self, bot_id: str, candle: int) -> bool:
        """足 candle の処理権を取る。重複起動した cron が同じ足で二重発注しないためのガード"""
        n = await self.db.execute(
            "UPDATE bot_state SET last_candle = ? WHERE bot_id = ? AND last_candle < ?", (candle, bot_id, candle)
        )
        return n > 0

    async def release_candle(self, bot_id: str, candle: int, claimed: int) -> None:
        """取った処理権を戻す。発注の前に落ちたときだけ呼ぶ (次の tick で同じ足をやり直す)。
        自分が取った値のままのときしか戻さないので、別の実行が先に進んでいたら何もしない"""
        await self.db.execute(
            "UPDATE bot_state SET last_candle = ? WHERE bot_id = ? AND last_candle = ?", (candle, bot_id, claimed)
        )

    async def save_monitor(self, r: BotRow) -> None:
        """監視用フィールドだけ更新 (口座は触らないので並行実行でも安全)"""
        await self.db.execute(
            "UPDATE bot_state SET peak_equity=?, day=?, day_start_equity=?, last_prices=?, updated_at=? WHERE bot_id=?",
            (r.peak_equity, r.day, r.day_start_equity, r.last_prices, r.updated_at, r.bot_id),
        )

    async def save_account(self, r: BotRow) -> bool:
        """口座と戦略状態を更新。読み込んだ後に他の実行が口座を変えていたら False (上書きしない)"""
        n = await self.db.execute(
            "UPDATE bot_state SET portfolio=?, targets=?, strategy_state=?, consecutive_losses=?, last_funding=?, "
            "updated_at=?, account_version=account_version+1 WHERE bot_id=? AND account_version=?",
            (r.portfolio, r.targets, r.strategy_state, r.consecutive_losses, r.last_funding, r.updated_at, r.bot_id, r.account_version),
        )
        if n > 0:
            r.account_version += 1
        return n > 0

    async def set_status(self, bot_id: str, status: str, reason: Optional[str], resume_at: Optional[int] = None) -> None:
        await self.db.execute(
            "UPDATE bot_state SET status=?, halt_reason=?, resume_at=? WHERE bot_id=?", (status, reason, resume_at, bot_id)
        )

    async def resume(self, bot_id: str, equity: float, now: int) -> None:
        """再開。ピーク・日初・連敗数を現在値から数え直さないと即座にまた停止する"""
        await self.db.execute(
            "UPDATE bot_state SET status='running', halt_reason=NULL, resume_at=NULL, auto_resumes=0, peak_equity=?, day_start_equity=?, "
            "consecutive_losses=0, updated_at=? WHERE bot_id=?",
            (equity, equity, now, bot_id),
        )

    async def halt_if_running(self, bot_id: str, reason: str) -> bool:
        """動いているときだけ停止にする。先に誰か (人間の手動停止など) が止めていたら何もせず False"""
        n = await self.db.execute(
            "UPDATE bot_state SET status='halted', halt_reason=?, resume_at=NULL WHERE bot_id=? AND status='running'",
            (reason, bot_id),
        )
        return n > 0

    async def schedule_resume(self, bot_id: str, reason: str, resume_at: int) -> bool:
        """自分が書いた停止 (理由 reason) のままのときだけ、再開の予定を書く。
        手仕舞いの間に手動で止め直された・再開された、のときは何もせず False"""
        n = await self.db.execute(
            "UPDATE bot_state SET resume_at=? WHERE bot_id=? AND status='halted' AND halt_reason=? AND resume_at IS NULL",
            (resume_at, bot_id, reason),
        )
        return n > 0

    async def auto_resume(self, bot_id: str, resume_at: int, equity: float, now: int) -> bool:
        """自動の再開。日初だけ数え直す (ピークと連敗数はそのまま。数え直すとドローダウンの上限が効かなくなる)。
        読んだ後に手動で止め直された・他の実行が先に再開した、のときは何もせず False"""
        n = await self.db.execute(
            "UPDATE bot_state SET status='running', halt_reason=NULL, resume_at=NULL, auto_resumes=auto_resumes+1, day_start_equity=?, updated_at=? "
            "WHERE bot_id=? AND status='halted' AND resume_at=?",
            (equity, now, bot_id, resume_at),
        )
        return n > 0

    async def add_fill(
        self, bot_id: str, f: Fill, order_id: Optional[str], reason: Optional[str], ex: Optional[ExecInfo] = None
    ) -> None:
        await self.db.execute(
            "INSERT INTO fills (bot_id, time, side, qty, price, fee, realized_pnl, order_id, reason, instrument, reduce, "
            "bench_price, delay_ms, gap_bps) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                bot_id, f.time, f.side, f.qty, f.price, f.fee, f.realized_pnl, order_id, reason, f.instrument, int(f.reduce),
                ex.bench_price if ex else None, ex.delay_ms if ex else None, ex.gap_bps if ex else None,
            ),
        )

    async def execution_rows(self, since: int, bot_id: Optional[str] = None) -> list[dict]:
        """遅れとバックテストとの差を記録した約定"""
        sql = "SELECT bot_id, qty, bench_price, delay_ms, gap_bps FROM fills WHERE time >= ? AND gap_bps IS NOT NULL"
        if bot_id:
            return await self.db.query(sql + " AND bot_id = ?", (since, bot_id))
        return await self.db.query(sql, (since,))

    async def add_equity(self, bot_id: str, p: EquityPoint) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO equity (bot_id, time, equity) VALUES (?,?,?)", (bot_id, p.time, p.equity)
        )

    async def add_event(self, bot_id: Optional[str], level: str, message: str, now: int) -> None:
        await self.db.execute(
            "INSERT INTO events (bot_id, time, level, message) VALUES (?,?,?,?)", (bot_id, now, level, message)
        )

    # ---- 外から届いた通知 ----
    async def add_signal(self, bot_id: str, symbol: str, payload: dict, now: int) -> None:
        await self.db.execute(
            "INSERT INTO signals (bot_id, time, symbol, payload) VALUES (?,?,?,?)",
            (bot_id, now, symbol, json.dumps(payload, ensure_ascii=False)),
        )

    async def pending_signals(self, bot_id: str, limit: int = 500) -> list[dict[str, Any]]:
        """まだ戦略に渡していない通知 (古い順)"""
        rows = await self.db.query(
            "SELECT id, time, symbol, payload FROM signals WHERE bot_id=? AND consumed_at IS NULL ORDER BY id LIMIT ?",
            (bot_id, limit),
        )
        return [{"id": r["id"], "time": r["time"], "symbol": r["symbol"], "data": json.loads(r["payload"] or "{}")} for r in rows]

    async def consume_signals(self, bot_id: str, upto_id: int, now: int) -> None:
        await self.db.execute(
            "UPDATE signals SET consumed_at=? WHERE bot_id=? AND consumed_at IS NULL AND id<=?", (now, bot_id, upto_id)
        )

    async def signal_stats(self, since: int) -> dict[str, dict[str, int]]:
        """bot ごとの {"recent": since 以降に届いた件数, "last": 最後に届いた時刻 (ms)}。通知が来たことのある bot だけ"""
        rows = await self.db.query(
            "SELECT bot_id, SUM(CASE WHEN time >= ? THEN 1 ELSE 0 END) AS recent, MAX(time) AS last FROM signals GROUP BY bot_id",
            (since,),
        )
        return {r["bot_id"]: {"recent": int(r["recent"] or 0), "last": int(r["last"] or 0)} for r in rows}

    async def recent_signals(self, since: int, limit: int = 30) -> list[dict]:
        """since 以降に届いた通知 (新しい順、全 bot)。監視の一覧用"""
        return await self.db.query(
            "SELECT id, bot_id, time, symbol, payload, consumed_at FROM signals WHERE time >= ? ORDER BY id DESC LIMIT ?",
            (since, limit),
        )

    async def signal_rows(self, bot_id: str, limit: int = 100) -> list[dict]:
        """新しい順"""
        return await self.db.query("SELECT * FROM signals WHERE bot_id=? ORDER BY id DESC LIMIT ?", (bot_id, limit))

    async def fills(self, bot_id: str, limit: int = 1000) -> list[Fill]:
        rows = await self.fill_rows(bot_id, limit)
        return [
            Fill(r["time"], r["side"], r["qty"], r["price"], r["fee"], r["realized_pnl"], r.get("instrument") or "", bool(r.get("reduce")))
            for r in rows
        ]

    async def fill_rows(self, bot_id: str, limit: int = 1000) -> list[dict]:
        """古い順 (直近 limit 件)"""
        return await self.db.query(
            "SELECT * FROM (SELECT * FROM fills WHERE bot_id=? ORDER BY time DESC, id DESC LIMIT ?) ORDER BY time, id",
            (bot_id, limit),
        )

    async def equity(self, bot_id: str, since: int = 0) -> list[EquityPoint]:
        rows = await self.db.query(
            "SELECT time, equity FROM equity WHERE bot_id=? AND time >= ? ORDER BY time", (bot_id, since)
        )
        return [EquityPoint(r["time"], r["equity"]) for r in rows]

    async def rows(self) -> list[BotRow]:
        """DB にある全 bot の行 (今のデプロイに含まれない bot も含む)"""
        return [_row(r) for r in await self.db.query("SELECT * FROM bot_state ORDER BY bot_id")]

    async def error_counts(self, since: int) -> dict[str, int]:
        rows = await self.db.query(
            "SELECT bot_id, COUNT(*) AS n FROM events WHERE level='error' AND time >= ? AND bot_id IS NOT NULL GROUP BY bot_id",
            (since,),
        )
        return {r["bot_id"]: int(r["n"]) for r in rows}

    async def save_heartbeat(self, time: int, build: str, bots: int, errors: int, duration_ms: int, lag_ms: int = 0) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO heartbeat (name, time, build, bots, errors, duration_ms, lag_ms) VALUES ('tick',?,?,?,?,?,?)",
            (time, build, bots, errors, duration_ms, lag_ms),
        )

    async def heartbeat(self) -> Optional[dict]:
        rows = await self.db.query("SELECT * FROM heartbeat WHERE name='tick'")
        return rows[0] if rows else None

    async def events(self, bot_id: Optional[str] = None, limit: int = 50) -> list[dict]:
        if bot_id:
            return await self.db.query("SELECT * FROM events WHERE bot_id=? ORDER BY id DESC LIMIT ?", (bot_id, limit))
        return await self.db.query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
