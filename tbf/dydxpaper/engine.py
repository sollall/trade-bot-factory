"""時刻は受信順の epoch ms。入力は公開データだけ。注文はメモリ内でのみ扱う。"""

from __future__ import annotations

import math
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Config:
    # 現物オラクルと無期限先物の平時の差を除き、急変後の戻りで待ち受ける。
    gap_bp: float = 12
    rebound_bp: float = 4
    offset_bp: float = 22
    size_btc: float = 0.003
    window_ms: int = 1500
    entry_delay_ms: int = 300
    ttl_ms: int = 2500
    hedge_delay_ms: int = 200
    exit_delay_ms: int = 300
    max_hold_ms: int = 10000
    cooldown_ms: int = 3000
    ref_age_ms: int = 750
    book_age_ms: int = 1500
    oracle_age_ms: int = 120000
    trade_lag_ms: int = 3000
    execution_timeout_ms: int = 3000
    maker_bp: float = 1
    taker_bp: float = 5
    hedge_fee_bp: float = 5
    slip_bp: float = 1
    take_bp: float = 3
    stop_bp: float = 30

    def __post_init__(self):
        for f in fields(self):
            x = getattr(self, f.name)
            if type(x) not in (int, float) or not math.isfinite(x) or x < 0:
                raise ValueError(f.name)
            if f.name.endswith("_ms") and (type(x) is not int or not x):
                raise ValueError(f.name)
            if f.name.endswith("_bp") and x >= 10000:
                raise ValueError(f.name)
        if not 0 < self.rebound_bp < self.gap_bp or not self.offset_bp or not self.stop_bp:
            raise ValueError("gap_bp > rebound_bp > 0、offset_bp と stop_bp は正の値にしてください")
        if self.size_btc < 0.0001 or abs(self.size_btc * 10000 - round(self.size_btc * 10000)) > 1e-6:
            raise ValueError("size_btc は 0.0001 刻みです")


@dataclass(frozen=True)
class BBO:
    ts: int
    source: int
    bid: float
    ask: float
    bid_size: float
    ask_size: float

    @property
    def mid(self):
        return (self.bid + self.ask) / 2

    def execute(self, side, qty, slip):
        price, size = (self.ask, self.ask_size) if side == 1 else (self.bid, self.bid_size)
        if size >= qty:
            return price * (1 + side * slip / 10000)
        return None


@dataclass
class Signal:
    start: int
    side: int  # dYdX で買い = 1、売り = -1
    oracle: float
    basis: float
    extreme: float
    update: int | None = None
    limit: int = 0
    active: int = 0
    expires: int = 0
    resting: bool = False

    @property
    def forecast(self):
        return self.extreme / self.basis


@dataclass
class Position:
    filled: int
    qty: float
    kind: str
    hedge: float | None = None
    exit_at: int | None = None
    reason: str = ""


class Engine:
    """単一の候補→指値→約定→ヘッジ→両脚決済。常に最大1組。"""

    def __init__(self, cfg: Config, write: Callable[[dict], None]):
        self.c = cfg
        self.write = write
        self.stats = Counter()
        self.now = self.next_start = 0
        self.ref = self.book = None
        self.oracle = 0.0
        self.oracle_at = self.oracle_source = 0
        self.signal: Signal | None = None
        self.pos: Position | None = None
        self.ids = {}
        self.history = deque()
        self.basis = 0.0
        self.basis_at = self.warm = 0
        self.halted = False
        self.max_gap = 0.0

    def log(self, event, **details):
        self.stats[event] += 1
        self.write(dict(ts=self.now, event=event, **details))

    def _clear(self, reason):
        if self.pos:
            # 不明な損益は勝ちにも負けにも足さず、次の新規建てを止める。
            self.log("unpriced", failure=reason, **vars(self.pos))
            self.halted = True
        elif self.signal:
            self.log("cancel", reason=reason, limit=self.signal.limit)
        self.signal = self.pos = None
        self.next_start = self.now + self.c.cooldown_ms

    def stop(self):
        self._clear("stopped")

    def _reset(self, reason, venue=None):
        self._clear(reason)
        if venue != "dydx":
            self.ref = None
        self.history.clear()
        self.basis = 0.0
        if venue != "binance":
            self.book = None
            self.oracle = 0.0
            self.oracle_at = self.oracle_source = 0

    def status(self, event):
        return dict(ts=self.now, event=event, counts=dict(self.stats), gap_bp=self.max_gap,
                    ready=self._ready(), halted=self.halted)

    def _fresh(self, quote, limit):
        return quote is not None and self.now - min(quote.ts, quote.source) <= limit

    def _ready(self):
        return (self._fresh(self.ref, self.c.ref_age_ms)
                and self._fresh(self.book, self.c.book_age_ms)
                and self.oracle > 0 and self.now - self.oracle_at <= self.c.oracle_age_ms)

    def on(self, ts: int, e: dict):
        if type(ts) is not int or ts < self.now:
            raise ValueError("受信時刻が逆行しています")
        self.now = ts
        k = e["type"]
        if k == "reset":
            self._reset("disconnect", e["venue"])
            self.log("disconnect", venue=e["venue"], reason=e["reason"])
            return
        if k == "book_unavailable":
            self.book = None
            self.stats[k] += 1
            return
        if k == "tick":
            if self._ready():
                self.stats["ready_ticks"] += 1
            self._advance()
            return
        if k not in ("oracle", "book", "ref", "trade"):
            raise ValueError(k)
        self.stats[k] += 1
        source = e.get("source_ms") or ts
        if type(source) is not int or source > ts + 100:
            self._reset("clock")
            self.log("invalid", feed=k)
            return
        if k in ("book", "ref"):
            a = BBO(ts, source, e["bid"], e["ask"], e["bid_size"], e["ask_size"])
            old = getattr(self, k)
            if not (0 < a.bid < a.ask and a.bid_size > 0 and a.ask_size > 0
                    and all(math.isfinite(v) for v in (a.bid, a.ask, a.bid_size, a.ask_size))):
                self._reset("bad_book")
                self.log("invalid", feed=k)
                return
            if old and source < old.source:
                self.stats["out_of_order"] += 1
                return
            setattr(self, k, a)
        elif k == "oracle":
            if not 0 < e["price"] < math.inf:
                raise ValueError("oracle")
            if source < self.oracle_source:
                self.stats["old_oracle"] += 1
                return
            self.oracle_at, self.oracle_source, self.oracle = source, e.get("source_ms") or 0, e["price"]
            self.log("oracle_price", price=self.oracle, source_ms=self.oracle_source or None,
                     lag_ms=ts-source if self.oracle_source else None)
            if ts - source > self.c.trade_lag_ms:
                # 更新を捨てると古いオラクルとの差を売買してしまう。基準を作り直す。
                self.stats["late_update"] += 1
                self.basis = 0.0
                if self.signal and not self.signal.resting:
                    self._clear("late_update")
            s = self.signal
            if (s and not self.pos and (not s.expires or source < s.expires)
                    and s.update is None and s.side * (self.oracle - s.forecast) <= 0):
                s.update = source
                self.log("oracle_hit" if source > s.start else "late_oracle",
                         price=self.oracle, source_ms=source, elapsed_ms=ts-s.start,
                         after_activation=bool(s.resting and source > s.active))
        self._advance()
        if k == "trade":
            self._trade(e)
        elif k == "ref" and not self.pos and not self.halted:
            self._signal()

    def _signal(self):
        if not self._ready():
            self.history.clear()
            self.basis = 0.0
            return
        c, t, mid = self.c, self.now, self.ref.mid
        if not self.basis or t - self.basis_at > c.ref_age_ms:
            self.history.clear()
            self.basis = mid / self.oracle
            self.basis_at = self.warm = t
        # 急変そのものを直前の平常値に混ぜない。候補の間は固定。
        prior = self.basis
        if not self.signal:
            self.basis += (mid / self.oracle - self.basis) * (1 - math.exp(-(t-self.basis_at)/30000))
        self.basis_at = t
        while self.history and self.history[0][0] < t - c.window_ms:
            self.history.popleft()
        if not self.history or t - self.history[-1][0] >= 10:
            self.history.append((t, mid))
        if t < self.next_start or t - self.warm < c.window_ms:
            return
        lag = (mid / (self.oracle * prior) - 1) * 10000
        self.max_gap = max(self.max_gap, abs(lag))
        s = self.signal
        if not s:
            if abs(lag) < c.gap_bp:
                return
            side = 1 if lag < 0 else -1
            move = max(side * (p / mid - 1) * 10000 for _, p in self.history)
            if move < c.gap_bp:
                return
            self.basis = prior
            self.signal = Signal(t, side, self.oracle, prior, mid)
            self.log("shock", side=side, oracle=self.oracle, ref=mid, gap_bp=lag)
            return
        if s.limit:
            return
        if s.side * (mid - s.extreme) < 0:
            s.extreme = mid
        rebound = s.side * (mid / s.extreme - 1) * 10000
        if rebound < c.rebound_bp:
            return
        # オラクル更新を先回りできた候補だけ。BTC-USD の刻みは $1。
        if s.side * (self.oracle - s.forecast) <= 0:
            self._clear("caught_up")
            return
        px = s.forecast * (1 - s.side * c.offset_bp / 10000)
        s.limit = math.floor(px) if s.side == 1 else math.ceil(px)
        s.active = t + c.entry_delay_ms
        s.expires = s.active + c.ttl_ms
        self.log("quote", side=s.side, limit=s.limit, active=s.active, expires=s.expires,
                 forecast=s.forecast, rebound_bp=rebound, ref=mid, oracle=self.oracle)

    def _advance(self):
        s, c, t = self.signal, self.c, self.now
        if not s:
            return
        if self.pos:
            self._manage(s, self.pos)
            return
        if not s.resting and not self._ready():
            self._clear("stale")
        elif not s.limit:
            if s.update is not None or t - s.start > c.window_ms:
                self._clear("caught_up" if s.update else "no_rebound")
        elif t >= s.expires + c.trade_lag_ms:
            self._clear("expired")
        elif not s.resting and t >= s.active:
            if t >= s.expires:
                self._clear("missed_activation")
            elif (s.side == 1 and s.limit >= self.book.ask) or (s.side == -1 and s.limit <= self.book.bid):
                self._clear("post_only")
            else:
                s.active = t
                s.resting = True
                self.log("resting", limit=s.limit)

    def _trade(self, e):
        uid = e["id"]
        if not uid or uid in self.ids:
            return
        self.ids[uid] = None
        if len(self.ids) > 4096:
            self.ids.pop(next(iter(self.ids)))
        source, px = e["source_ms"], e["price"]
        if e["side"] not in ("BUY", "SELL") or not (0 < px < math.inf and 0 < e["size"] < math.inf):
            raise ValueError("trade")
        if e["kind"] == "LIQUIDATED":
            self.log("liquidation", side=e["side"], price=px, size=e["size"], source_ms=source)
        elif e["kind"] != "LIMIT":
            return  # ADL は板上の約定に含めない
        s = self.signal
        if (not s or self.pos or not s.resting or not 0 <= self.now - source <= self.c.trade_lag_ms
                or not s.active < source < s.expires):
            return
        if e["side"] != ("SELL" if s.side == 1 else "BUY") or s.side * (px - s.limit) >= 0:
            return
        qty = min(e["size"], self.c.size_btc)
        self.pos = Position(self.now, qty, e["kind"])
        self.log("fill", side=s.side, price=s.limit, qty=qty, kind=e["kind"],
                 id=uid, source_ms=source, delay_ms=self.now-source,
                 oracle_seen=s.update is not None and s.active < s.update < source)

    def _manage(self, s, p):
        c, t = self.c, self.now
        ref_ok = self._fresh(self.ref, c.ref_age_ms)
        if p.hedge is None:
            due = p.filled + c.hedge_delay_ms
            if t > due + c.execution_timeout_ms:
                self._clear("hedge_timeout")
                return
            if not ref_ok or min(self.ref.ts, self.ref.source) < due:
                return
            # 部分約定が BTCUSDT の取引単位・最低額を満たさなければ片脚で撤退。
            if abs(p.qty * 1000 - round(p.qty * 1000)) > 1e-6 or p.qty * self.ref.bid < 50:
                p.hedge = 0.0
                p.exit_at, p.reason = t + c.exit_delay_ms, "unhedgeable"
                self.log("unhedgeable", qty=p.qty)
            else:
                p.hedge = self.ref.execute(-s.side, p.qty, c.slip_bp)
                if p.hedge is None:
                    return
                self.log("hedge", price=p.hedge, delay_ms=t-p.filled)
        if p.exit_at is None and t >= p.filled + c.max_hold_ms:
            p.exit_at, p.reason = t + c.exit_delay_ms, "time"
        if p.exit_at is not None and t > p.exit_at + c.execution_timeout_ms:
            self._clear("exit_timeout")
            return
        if (p.hedge and not ref_ok) or not self._fresh(self.book, c.book_age_ms) or self.book.ts <= p.filled:
            return
        a = self.book.execute(-s.side, p.qty, c.slip_bp)
        b = self.ref.execute(s.side, p.qty, c.slip_bp) if p.hedge else 0.0
        if a is None or b is None:
            return
        gross = s.side * p.qty * ((a - s.limit) + (p.hedge - b))
        fees = p.qty * (s.limit*c.maker_bp + a*c.taker_bp + (p.hedge + b)*c.hedge_fee_bp) / 10000
        net = gross - fees
        bp = net / (p.qty*s.limit) * 10000
        if p.exit_at is None:
            if bp >= c.take_bp or bp <= -c.stop_bp:
                p.exit_at, p.reason = t + c.exit_delay_ms, "take" if bp >= c.take_bp else "stop"
        elif self.book.ts >= p.exit_at and (not p.hedge or min(self.ref.ts, self.ref.source) >= p.exit_at):
            self.log("close", side=s.side, qty=p.qty, entry=s.limit, hedge=p.hedge, exit=a,
                     hedge_exit=b, kind=p.kind, reason=p.reason, hold_ms=t-p.filled,
                     gross=gross, fees=fees, net=net, bp=bp)
            self.pos = self.signal = None
            self.next_start = t + c.cooldown_ms
