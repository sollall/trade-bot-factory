"""指値と成行で共有する仮想口座。時刻はすべて UTC Unix ms。"""
import json
import math
import sqlite3
import tomllib
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

from .feeds import Market, Trade, WS
from .feeds import Quote

BP = 10000


@dataclass(frozen=True)
class Settings:
    order_usd: float
    min_usd: float
    max_open: int
    max_per_venue: int
    stale_ms: int
    max_skew_ms: int
    entry_latency_ms: int
    hedge_latency_ms: int
    unhedged_ms: int
    max_hold_s: int
    cooldown_s: int
    refresh_ms: int
    maker_latency_ms: int
    fill_fraction: float
    taker_enabled: bool
    gap_bp: float
    min_net_bp: float
    exit_bp: float
    slippage_bp: float
    fees: dict
    maker: dict

    @classmethod
    def read(cls, path):
        settings = tomllib.loads(Path(path).read_text())
        settings.setdefault("maker", {})
        return cls(**settings)

    def __post_init__(self):
        for name, x in vars(self).items():
            if name in ("fees", "maker", "taker_enabled"):
                continue
            if type(x) not in (float, int) or not math.isfinite(x) or x < 0:
                raise ValueError(name)
        if (type(self.taker_enabled) is not bool or not 0 < self.min_usd <= self.order_usd
                or not 0 < self.fill_fraction <= 1 or self.exit_bp >= self.gap_bp
                or self.gap_bp >= BP or self.slippage_bp >= BP
                or self.hedge_latency_ms >= self.unhedged_ms or self.refresh_ms <= self.maker_latency_ms
                or not self.stale_ms or not self.max_hold_s or not self.cooldown_s
                or any(type(n) is not int or n < 1 for n in (self.max_open, self.max_per_venue))):
            raise ValueError("売買条件または上限が不正です")
        venues = set(self.fees)
        if ("binance" not in venues or len(venues) < 2
                or not venues <= set(WS) | {"binance", "paradex"}
                or not set(self.maker) <= venues - {"binance"}):
            raise ValueError("対象取引所が不正です")
        for maker, taker in self.fees.values():
            if not all(type(x) in (float, int) and 0 <= x < BP for x in (maker, taker)):
                raise ValueError("手数料の設定が不正です")
        for rules in self.maker.values():
            for symbol, gap in rules.items():
                if not symbol.endswith("USDT") or type(gap) not in (int, float) or not 0 < gap < BP:
                    raise ValueError(f"指値設定が不正です {symbol}")


@dataclass
class Position:
    mode: str
    entry: Market
    side: int  # 入口の買いは +1
    qty: float
    price: float
    opened: int
    hedge: Market | None = None
    hedge_px: float = 0
    hedged: int = 0
    late: bool = False


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS hybrid_config(data TEXT);
        CREATE TABLE IF NOT EXISTS hybrid_log(
            ms INTEGER, symbol TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS hybrid_open(symbol TEXT PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS hybrid_stats(
            name TEXT PRIMARY KEY, n INTEGER);
        """)

    def bind(self, cfg):
        raw = json.dumps(asdict(cfg), sort_keys=True)
        row = self.db.execute("SELECT data FROM hybrid_config").fetchone()
        if row and row[0] != raw:
            raise ValueError("条件が異なります。別の --db を指定してください")
        if not row:
            with self.db:
                self.db.execute("INSERT INTO hybrid_config VALUES (?)", (raw,))

    def restore(self):
        for (raw,) in self.db.execute("SELECT data FROM hybrid_open"):
            fields = json.loads(raw)
            for key in ("entry", "hedge"):
                if fields[key]:
                    fields[key] = Market(**fields[key])
            yield Position(**fields)

    def save(self, now, kind, p, **extra):
        state = asdict(p)
        symbol = p.entry.symbol
        with self.db:
            self.db.execute("INSERT INTO hybrid_log VALUES (?,?,?,?)",
                            (now, symbol, kind, json.dumps(state | extra)))
            if kind in ("close", "flatten"):
                self.db.execute("DELETE FROM hybrid_open WHERE symbol=?", (symbol,))
            else:
                self.db.execute("INSERT OR REPLACE INTO hybrid_open VALUES (?,?)",
                                (symbol, json.dumps(state)))

    def flush(self, counts):
        with self.db:
            self.db.executemany("""INSERT INTO hybrid_stats VALUES (?,?)
                ON CONFLICT(name) DO UPDATE SET n=n+excluded.n""", counts.items())
        counts.clear()

    def report(self, pairs=False):
        summary = defaultdict(Counter)
        results = defaultdict(Counter)
        for kind, raw in self.db.execute("SELECT kind,data FROM hybrid_log"):
            event = json.loads(raw)
            r = summary[event["mode"], event["entry"]["venue"]]
            r[kind] += 1
            r["net"] += event.get("net", 0)
            if pairs and kind in ("close", "flatten"):
                target = event["hedge"]["venue"] if event["hedge"] else "flatten"
                key = (event["mode"], event["entry"]["symbol"], event["entry"]["venue"], target)
                row = results[key]
                row["count"] += 1
                row["wins"] += int(event["net"] > 0)
                row["timeout"] += int(event["timeout"])
                for field in ("gross", "fee", "net"):
                    row[field] += event[field]
        print("paper     venue      entry hedge late close flatten net_USD")
        for (mode, v), r in sorted(summary.items()):
            print(f"{mode:9} {v:10} {r['entry']:5} {r['hedge']:5} {r['late']:4} "
                  f"{r['close']:5} {r['flatten']:7} {r['net']:8.2f}")
        print(f"決済済み合計 {sum(s['net'] for s in summary.values()):.2f} USD")
        if results:
            print("方式 銘柄 入口 ヘッジ 決済数 勝数 時間切れ 粗損益 手数料 純損益(USD)")
            for key, row in sorted(results.items()):
                print(*key, row["count"], row["wins"], row["timeout"],
                      *(f"{row[k]:.4f}" for k in ("gross", "fee", "net")))
        for p in self.restore():
            other = p.hedge.venue if p.hedge else "未ヘッジ"
            print(f"未決済 {p.mode} {p.entry.symbol} {p.entry.venue} "
                  f"{p.qty*p.side:g} @ {p.price:g} / {other} @ {p.hedge_px:g}")
        print(" ".join(f"{k}={n}" for k, n in self.db.execute(
            "SELECT name,n FROM hybrid_stats ORDER BY name")))


@dataclass(frozen=True)
class Order:
    start: int
    end: int
    buy: float
    sell: float


@dataclass(frozen=True)
class Route:
    entry: Market
    hedge: Market
    side: int
    qty: float
    net_bp: float


def take(q, side):
    return (q.ask, q.ask_qty) if side > 0 else (q.bid, q.bid_qty)


def rounded(ref, gap, tick, side):
    px = Decimal(str(ref)) * (1 - side * Decimal(str(gap)) / BP)
    unit = Decimal(str(tick))
    return float((px / unit).to_integral_value(
        rounding=ROUND_FLOOR if side > 0 else ROUND_CEILING) * unit)


class Portfolio:
    def __init__(self, cfg, ledger, ticks):
        ledger.bind(cfg)
        self.cfg, self.ledger, self.ticks = cfg, ledger, ticks
        self.positions = {p.entry.symbol: p for p in ledger.restore()}
        self.books = defaultdict(dict)
        self.orders = defaultdict(deque)
        self.staged = {}
        self.pending = {}
        self.next_grid = 0
        self.counts = Counter()
        self.dirty = set()
        self.seen = {}
        self.cooldown = {s: ms + cfg.cooldown_s * 1000 for s, ms in ledger.db.execute(
            "SELECT symbol,max(ms) FROM hybrid_log WHERE kind IN ('close','flatten') GROUP BY symbol")}

    def reset(self, m):
        self.books[m.symbol].pop(m, None)
        self.orders.pop(m, None)
        self.staged.pop(m, None)
        if m.venue == "binance":
            self.clear_orders(m.symbol)
        pending = self.pending.get(m.symbol)
        if pending and m in (pending[1].entry, pending[1].hedge):
            self.counts["interrupted"] += 1
            del self.pending[m.symbol]

    def clear_orders(self, symbol):
        for m in set(self.orders) | set(self.staged):
            if m.symbol == symbol:
                self.orders.pop(m, None)
                self.staged.pop(m, None)

    def book(self, m, q):
        if not (0 < q.bid < q.ask < math.inf and 0 < q.bid_qty < math.inf
                and 0 < q.ask_qty < math.inf and 0 < q.ms <= q.received + 250):
            self.reset(m)
            return
        if m in self.staged:
            self.activate(m, q.received)
        current = self.books[m.symbol].get(m)
        if current and q.ms < current.ms:
            return
        self.books[m.symbol][m] = q
        self.dirty.add(m.symbol)

    def fresh(self, m, now):
        q = self.books[m.symbol].get(m)
        if q and 0 <= now - q.received <= self.cfg.stale_ms and -250 <= now-q.ms <= self.cfg.stale_ms:
            return q
        return None

    def available(self, venue):
        return sum(venue in (p.entry.venue, p.hedge.venue if p.hedge else None)
                   for p in self.positions.values()) < self.cfg.max_per_venue

    def allowed(self, sym, now):
        return (sym not in self.positions and self.cooldown.get(sym, 0) <= now
                and len(self.positions) < self.cfg.max_open
                and all(p.hedge for p in self.positions.values()))

    def fee(self, m, maker=False):
        return self.cfg.fees[m.venue][0 if maker else 1]

    def market_price(self, price, side):
        return price * (1 + side * self.cfg.slippage_bp / BP)

    def others(self, m, now, side, anchor=None):
        for other in self.books[m.symbol]:
            if other.venue == m.venue or not self.available(other.venue):
                continue
            q = self.fresh(other, now)
            if not q or (anchor and abs(anchor.ms - q.ms) > self.cfg.max_skew_ms):
                continue
            px, qty = take(q, side)
            yield other, px, qty

    def route(self, sym, now, selected=None):
        """買いは ask、売りは bid。入口・ヘッジの両側に表示された量だけを使う。"""
        best = None
        for m in self.books[sym]:
            if m.venue == "binance" or (selected and m != selected.entry) or not self.available(m.venue):
                continue
            q = self.fresh(m, now)
            if not q:
                continue
            for side in ((selected.side,) if selected else (1, -1)):
                px, size = take(q, side)
                for other, hedge, depth in self.others(m, now, -side, q):
                    gross = side * (hedge - px) / px * BP
                    if gross < self.cfg.gap_bp:
                        continue
                    # 収束を仮定した往復費用。実際の損益は決済価格で再計算する。
                    net = gross - 2*(self.fee(m)+self.fee(other)) - 4*self.cfg.slippage_bp
                    qty = min(size, depth, self.cfg.order_usd / self.market_price(px, side))
                    if selected:
                        qty = min(qty, selected.qty)
                    if net < self.cfg.min_net_bp or qty * min(px, hedge) < self.cfg.min_usd:
                        continue
                    if best is None or net > best.net_bp:
                        best = Route(m, other, side, qty, net)
        return best

    def grid(self, now):
        # 約定の取引所時刻から有効だった注文を選べるよう直近の旧注文も保持。
        cfg = self.cfg
        for m, tick in self.ticks.items():
            history = self.orders[m]
            while history and history[0].end < now - cfg.stale_ms:
                history.popleft()
            ref = self.fresh(Market("binance", m.symbol, m.symbol), now)
            q = self.fresh(m, now)
            if not ref or not q or not self.allowed(m.symbol, now) or not self.available(m.venue):
                continue
            gap = cfg.maker[m.venue][m.symbol]
            bid = rounded(ref.bid, gap, tick, 1)
            ask = rounded(ref.ask, gap, tick, -1)
            start = now + cfg.maker_latency_ms
            buy = bid if 0 < bid < q.ask else 0
            sell = ask if ask > q.bid else 0
            if buy or sell:
                self.staged[m] = Order(start, start+cfg.refresh_ms, buy, sell)

    def activate(self, m, now):
        order = self.staged[m]
        if now < order.start:
            return
        del self.staged[m]
        # 反映直前の気配で post-only を再判定。既に跨いでいる側は捨てる。
        q = self.fresh(m, order.start)
        if not q or not self.allowed(m.symbol, now) or not self.available(m.venue):
            return
        buy = order.buy if order.buy < q.ask else 0
        sell = order.sell if order.sell > q.bid else 0
        if buy or sell:
            self.orders[m].append(Order(order.start, order.end, buy, sell))
            self.counts[f"quoted.{m.venue}.{m.symbol}"] += 1

    def trade(self, t: Trade, now):
        m, cfg = t.market, self.cfg
        if (m not in self.ticks or not 0 <= now-t.ms <= cfg.stale_ms
                or not 0 < t.price < math.inf or not 0 < t.qty < math.inf):
            return
        if m in self.staged:
            self.activate(m, now)
        key = m, t.uid
        while self.seen and self.seen[next(iter(self.seen))] < now-cfg.stale_ms:
            del self.seen[next(iter(self.seen))]
        if key in self.seen:
            return
        self.seen[key] = now
        o = next((o for o in reversed(self.orders.get(m, ())) if o.start <= t.ms < o.end), None)
        if not o:
            return
        side = -1 if t.buy else 1
        px = o.sell if t.buy else o.buy
        if not px or side * (px-t.price) <= 0:
            return
        if not self.allowed(m.symbol, now) or not self.available(m.venue):
            self.counts["maker_blocked"] += 1
            return
        qty = min(t.qty*cfg.fill_fraction, cfg.order_usd/px)
        if qty <= 0:
            return
        # 既に刺さった少額やヘッジ不能の注文も記録する。
        self.enter(Position("maker", m, side, qty, px, now), trigger=asdict(t), order=asdict(o))

    def enter(self, p, **info):
        self.ledger.save(p.opened, "entry", p, **info)
        self.positions[p.entry.symbol] = p
        self.clear_orders(p.entry.symbol)
        if self.pending:
            self.counts["interrupted"] += len(self.pending)
            self.pending.clear()

    def hedge(self, p, now):
        side = -p.side
        if now < p.opened + self.cfg.hedge_latency_ms:
            return
        if now-p.opened >= self.cfg.unhedged_ms:
            if not p.late:
                p.late = True
                self.ledger.save(now, "late", p)
            q = self.fresh(p.entry, now)
            if q:
                px, depth = take(q, side)
                if depth >= p.qty:
                    self.settle(p, now, self.market_price(px, side), 0, "flatten")
                    return
        candidates = []
        for other, px, size in self.others(p.entry, now, side):
            if size < p.qty:
                continue
            price = self.market_price(px, side)
            # 初回約定後は差が消えていても反対売買を優先する。
            candidates.append((price * (1 + side*self.fee(other)/BP), other, price))
        if candidates:
            _, p.hedge, p.hedge_px = min(candidates, key=lambda row: side*row[0])
            p.hedged = now
            self.ledger.save(now, "hedge", p, quote=asdict(self.fresh(p.hedge, now)))

    def exit(self, p, now):
        a, b = self.fresh(p.entry, now), self.fresh(p.hedge, now)
        if not a or not b or abs(a.ms-b.ms) > self.cfg.max_skew_ms:
            return
        px, size = take(a, -p.side)
        hx, depth = take(b, p.side)
        if min(size, depth) < p.qty:
            return
        timeout = now-p.opened >= self.cfg.max_hold_s*1000
        if timeout or p.side * (hx-px)/hx*BP <= self.cfg.exit_bp:
            self.settle(p, now, self.market_price(px, -p.side), self.market_price(hx, p.side),
                        "close", timeout)

    def settle(self, p, now, px, hx, kind, timeout=False):
        gross = p.side*p.qty*((px-p.price)+(p.hedge_px-hx))
        cost = p.price*self.fee(p.entry, p.mode == "maker") + px*self.fee(p.entry)
        if p.hedge:
            cost += (p.hedge_px+hx)*self.fee(p.hedge)
        fee = cost*p.qty/BP
        self.ledger.save(now, kind, p, exit_px=px, hedge_exit_px=hx, timeout=timeout,
                         gross=gross, fee=fee, net=gross-fee)
        del self.positions[p.entry.symbol]
        self.cooldown[p.entry.symbol] = now+self.cfg.cooldown_s*1000

    def step(self, now):
        for p in list(self.positions.values()):
            if p.hedge:
                self.exit(p, now)
            else:
                self.hedge(p, now)
        for m in list(self.staged):
            self.activate(m, now)
        if now >= self.next_grid:
            self.grid(now)
            self.next_grid = now+self.cfg.refresh_ms
        if not self.cfg.taker_enabled:
            self.dirty.clear()
            return
        for sym, (due, route) in list(self.pending.items()):
            if now < due or sym not in self.pending:
                continue
            del self.pending[sym]
            current = self.route(sym, now, route) if self.allowed(sym, now) else None
            if not current:
                self.counts["expired"] += 1
                continue
            px, _ = take(self.fresh(current.entry, now), current.side)
            self.enter(Position("taker", current.entry, current.side, current.qty,
                                self.market_price(px, current.side), now),
                       signal=asdict(route), checked=asdict(current),
                       entry_quote=asdict(self.fresh(current.entry, now)),
                       hedge_quote=asdict(self.fresh(current.hedge, now)))
        for sym in sorted(self.dirty):
            if sym not in self.pending and self.allowed(sym, now):
                route = self.route(sym, now)
                if route:
                    self.counts["signals"] += 1
                    self.pending[sym] = (now+self.cfg.entry_latency_ms, route)
        self.dirty.clear()
