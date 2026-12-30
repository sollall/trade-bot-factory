"""One equal-quantity paper pair. Store each hourly payment and each fill atomically."""
import json
import math
import sqlite3
from dataclasses import asdict, dataclass

from tbf.promtext import Lines
from .market import HOUR, WINDOW

CAPITAL = 1000
FEE = .0006  # assumed taker fee plus slippage buffer, per fill
HOLD = 30 * 24 * HOUR


@dataclass
class Account:
    lt: float = CAPITAL / 2
    hl: float = CAPITAL / 2
    peak: float = CAPITAL
    qty: float = 0
    short: float = 0
    long: float = 0
    opened: int = 0
    through: int = 0
    cooldown: int = 0
    halted: bool = False


class Book:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS account(id INTEGER PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rates(hour INTEGER PRIMARY KEY, lt REAL, value REAL, hl REAL);
            CREATE TABLE IF NOT EXISTS payments(hour INTEGER PRIMARY KEY, oracle REAL, oracle_ts INTEGER,
                                                lt_usd REAL, hl_usd REAL);
            CREATE TABLE IF NOT EXISTS samples(ts INTEGER PRIMARY KEY, action TEXT, reason TEXT,
                oracle REAL, qty REAL, lt_bid REAL, lt_ask REAL, hl_bid REAL, hl_ask REAL,
                edge REAL, equity REAL, account TEXT);
        """)

    def close(self):
        self.db.close()

    def account(self):
        row = self.db.execute("SELECT body FROM account WHERE id=1").fetchone()
        return Account(**json.loads(row[0])) if row else Account()

    def window(self, ts):
        end = ts // HOUR * HOUR
        start = end - WINDOW * HOUR
        n, edge = self.db.execute(
            "SELECT count(*),sum(lt-hl) FROM rates WHERE hour>? AND hour<=?", (start, end)).fetchone()
        return edge if n == WINDOW else None

    def accrue(self, a, end):
        while a.through + HOUR <= end:
            hour = a.through + HOUR
            row = self.db.execute("SELECT value,hl FROM rates WHERE hour=?", (hour,)).fetchone()
            prior = self.db.execute("SELECT ts,oracle FROM samples WHERE ts<? AND ts>=? AND oracle IS NOT NULL "
                                    "ORDER BY ts DESC LIMIT 1", (hour, hour - 180)).fetchone()
            if not row or not prior:
                return False
            oracle_ts, oracle = prior
            lt, hl = row[0] * a.qty, -row[1] * oracle * a.qty
            self.db.execute("INSERT INTO payments VALUES (?,?,?,?,?)", (hour, oracle, oracle_ts, lt, hl))
            a.lt += lt
            a.hl += hl
            a.through = hour
        return True

    def decide(self, a, s, edge, q, prices):
        if a.halted:
            return "HALT", "venue balance limit", None
        if a.qty and not self.accrue(a, s.ts // HOUR * HOUR):
            return "REVIEW", "missing payment or pre-hour oracle", None
        if not prices:
            if a.qty:
                return "REVIEW", "insufficient depth", None
            return "SKIP", "insufficient depth", a.lt + a.hl
        lb, la, hb, ha = prices
        basis = abs((lb + la) / (hb + ha) - 1)
        if not a.qty:
            cash = a.lt + a.hl
            if edge is None or s.ts < a.cooldown or s.ts % HOUR < 60 or s.ts % HOUR >= HOUR - 60:
                return "SKIP", "history or time gate", cash
            if basis > .008 or min(lb, hb) * q < 10 or max(la, ha) * q > min(a.lt, a.hl) * .96:
                return "SKIP", "basis or size", cash
            cost = la - lb + ha - hb + FEE * sum(prices)
            if edge * HOLD / (WINDOW * HOUR) <= cost / s.oracle + .0005:
                return "SKIP", "carry below costs", cash
            a.qty, a.short, a.long = q, lb, ha
            a.opened, a.through = s.ts, s.ts // HOUR * HOUR
            a.lt -= q * lb * FEE
            a.hl -= q * ha * FEE
        lt = a.lt + q * (a.short - la - la * FEE)
        hl = a.hl + q * (hb - a.long - hb * FEE)
        equity = lt + hl
        if s.ts == a.opened:
            return "OPEN", "short Lighter, long xyz", equity
        risk = min(lt, hl) <= 250
        reason = ""
        if risk:
            reason = "risk"
        elif basis > .02:
            reason = "basis"
        elif s.ts - a.opened >= HOLD:
            reason = "expiry"
        elif edge is not None and edge <= 0:
            reason = "reversal"
        if reason:
            a.lt, a.hl, a.qty = lt, hl, 0
            a.cooldown = s.ts + HOUR
            a.halted = risk
            return "CLOSE", reason, equity
        return "HOLD", "", equity

    def record(self, ts, history, s=None, error=""):
        with self.db:
            last = self.db.execute("SELECT max(ts) FROM samples").fetchone()[0]
            if last is not None and ts <= last:
                return "IGNORE"
            self.db.executemany("INSERT OR IGNORE INTO rates VALUES (?,?,?,?)",
                                ((h, *row) for h, row in history.items() if h <= ts and h % HOUR == 0))
            a = self.account()
            edge = self.window(ts)
            prices = None
            q = a.qty
            if s is None:
                action, reason, equity = "ERROR", error, None
            else:
                if not q:
                    budget = min(CAPITAL / 2, a.lt, a.hl) * .95
                    q = math.floor(budget * 100 / max(s.lt_ask[0][0], s.hl_ask[0][0])) / 100
                prices = s.prices(q) if q >= .03 else None
                action, reason, equity = self.decide(a, s, edge, q, prices)
            if equity is not None:
                a.peak = max(a.peak, equity)
            body = json.dumps(asdict(a), allow_nan=False)
            self.db.execute("INSERT OR REPLACE INTO account VALUES (1,?)", (body,))
            self.db.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (ts, action, reason, s.oracle if s else None, q, *(prices or [None]*4), edge, equity, body))
            self.db.execute("DELETE FROM samples WHERE ts<? AND action IN ('SKIP','ERROR')", (ts - 14*86400,))
            return action

    def latest(self):
        return self.db.execute("SELECT ts,action,reason,edge,equity FROM samples ORDER BY ts DESC LIMIT 1").fetchone()

    def report(self):
        row = self.latest()
        if not row:
            return "PAPER CBRS | 未観測"
        ts, action, reason, edge, equity = row
        pnl = "未評価" if equity is None else f"{equity - CAPITAL:+.4f} USD"
        diff = "欠測" if edge is None else f"{edge:+.3%}"
        return f"PAPER CBRS | {ts} {action} {reason} | 7日差 {diff} | 保有 {self.account().qty} | 累積試算 {pnl}"

    def metrics(self, now):
        out, a = Lines(), self.account()
        ts, action, _, edge, equity = self.latest() or (0, "", "", None, None)
        labels = {"mode": "paper", "bot": "cbrs_funding"}
        healthy = bool(ts) and action not in ("ERROR", "REVIEW", "HALT") and 0 <= now - ts <= 150

        def gauge(name, value, **extra):
            out.metric(name, name, "gauge", [(labels | extra, value)])

        gauge("tbf_bot_running", int(healthy))
        gauge("tbf_bot_info", 1, description="CBRS Lighter売り・xyz買い", category="金利差")
        gauge("tbf_bot_updated_timestamp_seconds", ts)
        gauge("tbf_bot_errors_1h", self.db.execute(
            "SELECT count(*) FROM samples WHERE ts>=? AND action IN ('ERROR','REVIEW')", (now-HOUR,)).fetchone()[0])
        gauge("tbf_bot_capital_usd", CAPITAL)
        gauge("tbf_bot_peak_equity_usd", a.peak)
        out.metric("tbf_bot_position_qty", "Position size", "gauge",
                   [(labels | {"instrument": name}, qty) for name, qty in
                    (("Lighter:CBRS", -a.qty), ("xyz:CBRS", a.qty))])
        if healthy and edge is not None:
            gauge("cbrspaper_funding_spread_7d", edge)
        if healthy and equity is not None:
            gauge("tbf_bot_equity_usd", equity)
            gauge("tbf_bot_return_ratio", equity / CAPITAL - 1)
            gauge("tbf_bot_drawdown_ratio", 1 - equity / a.peak)
        return out.text()
