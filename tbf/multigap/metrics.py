"""紙上売買の集計をイベントループから取得。DB の全件走査は起動時のみ。"""
import json
import logging
from collections import Counter, deque

from tbf.pdxgap.account import CAPITAL_USD
from tbf.promtext import Lines, price_text

from .portfolio import BP, take

LABELS = {"mode": "paper", "bot": "multigap"}
METHODS = {"maker": "指値", "taker": "成行"}


def route(method, entry, hedge):
    return f"{METHODS[method]} · {entry} → {hedge}"


class FeedErrors(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.times = deque()

    def emit(self, record):
        now = record.created * 1000
        self.times.append(now)
        self.last_hour(now)

    def last_hour(self, now):
        while self.times and self.times[0] <= now - 3600000:
            self.times.popleft()
        return len(self.times)


class Metrics:
    def __init__(self, runtime):
        self.runtime = runtime
        self.cursor = 0
        self.events = Counter()
        self.net = 0.0
        self.methods = {k: Counter() for k in METHODS}
        self.history = deque(maxlen=30)
        self.errors = FeedErrors()
        self.db = runtime.bot.ledger.db
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS hybrid_equity (
                id INTEGER PRIMARY KEY CHECK (id=1), peak REAL, max_dd REAL)""")
        self.peak, self.max_dd = self.db.execute(
            "SELECT peak,max_dd FROM hybrid_equity WHERE id=1").fetchone() or (CAPITAL_USD, 0.0)
        self.update()

    def update(self):
        rows = self.runtime.bot.ledger.db.execute(
            "SELECT rowid,ms,kind,data FROM hybrid_log WHERE rowid > ? ORDER BY rowid", (self.cursor,))
        for rowid, stamp, kind, data in rows:
            self.events[kind] += 1
            if kind in ("close", "flatten"):
                event = json.loads(data)
                self.net += event["net"]
                totals = self.methods[event["mode"]]
                totals["closed"] += 1
                totals["net"] += event["net"]
                totals["flatten"] += int(kind == "flatten")
                hedge = event["hedge"]["venue"] if event["hedge"] else "片側撤退"
                self.history.append(({
                    **LABELS, "instrument": event["entry"]["symbol"], "id": rowid,
                    "route": route(event["mode"], event["entry"]["venue"], hedge),
                    "side": "long" if event["side"] > 0 else "short",
                    "opened_ms": event["opened"], "entry": price_text(event["price"]),
                    "exit": price_text(event["exit_px"]), "qty": f"{event['qty']:.10g}",
                    "pnl": f"{event['net']:.10g}",
                    "ret": f"{event['net'] / (event['price'] * event['qty']):.10g}", "excluded": "no",
                }, stamp / 1000))
            self.cursor = rowid

    def render(self, now):
        marks, equity = self.sample(now)
        rt = self.runtime
        out = Lines()
        books = []
        for venue, group in rt.groups.items():
            valid = sum(rt.bot.fresh(m, now) is not None for m in group.values())
            for state, count in (("target", len(group)), ("fresh", valid)):
                books.append(({"venue": venue, "state": state}, count))
        out.metric("multigap_books", "Markets by venue and book state.", "gauge", books)
        out.metric("multigap_last_step_seconds", "Last paper loop iteration.", "gauge",
                   [({}, rt.last_step / 1000)])
        out.metric("multigap_events_total", "Paper events since DB creation.", "counter",
                   [({"kind": k}, self.events[k]) for k in ("entry", "hedge", "late", "close", "flatten")])
        out.metric("multigap_net_usd", "Realized paper PnL after fees.", "gauge", [({}, self.net)])
        positions = list(rt.bot.positions.values())
        out.metric("multigap_positions", "Open paper positions.", "gauge",
                   [({"state": "hedged"}, sum(p.hedge is not None for p in positions)),
                    ({"state": "unhedged"}, sum(p.hedge is None for p in positions))])
        self.dashboard(out, now, marks, equity)
        return out.text()

    def mark(self, p, now):
        """決済側の気配と支払済み手数料で評価する。出口の滑り・手数料は決済時に反映。"""
        bot = self.runtime.bot
        entry = bot.fresh(p.entry, now)
        if not entry:
            return None
        px = take(entry, -p.side)[0]
        pnl = p.side * (px - p.price) - p.price * bot.fee(p.entry, p.mode == "maker") / BP
        gap = None
        if p.hedge:
            hedge = bot.fresh(p.hedge, now)
            if not hedge or abs(entry.ms - hedge.ms) > bot.cfg.max_skew_ms:
                return None
            hx = take(hedge, p.side)[0]
            pnl += p.side * (p.hedge_px - hx) - p.hedge_px * bot.fee(p.hedge) / BP
            gap = p.side * (hx - px) / hx
        return px, p.qty * pnl, gap

    def sample(self, now):
        """収集間隔に依存しないよう、bot の定期処理でも評価する。"""
        self.update()
        rt = self.runtime
        marks = {s: self.mark(p, now) for s, p in rt.bot.positions.items()}
        if not rt.last_step or not 0 <= now - rt.last_step <= 5000 or None in marks.values():
            return marks, None
        equity = CAPITAL_USD + self.net + sum(m[1] for m in marks.values())
        peak = max(self.peak, equity)
        dd = max(self.max_dd, 1 - equity / peak)
        if (peak, dd) != (self.peak, self.max_dd):
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO hybrid_equity VALUES (1,?,?)", (peak, dd))
            self.peak, self.max_dd = peak, dd
        return marks, equity

    def dashboard(self, out, now, marks, equity):
        rt = self.runtime
        bot = rt.bot

        def gauge(name, value):
            out.metric(name, name, "gauge", [(LABELS, value)])

        ready = sum(len({m.venue for m in group if bot.fresh(m, now)}) >= 2
                    for group in bot.books.values())
        running = bool(rt.last_step and 0 <= now - rt.last_step <= 5000 and ready)
        gauge("tbf_bot_running", int(running))
        gauge("tbf_bot_errors_1h", self.errors.last_hour(now))
        gauge("tbf_bot_updated_timestamp_seconds", rt.last_step / 1000)
        gauge("tbf_bot_capital_usd", CAPITAL_USD)
        gauge("tbf_bot_peak_equity_usd", self.peak)
        gauge("gap_paper_ready_markets", ready)
        gauge("gap_paper_equity_available", int(equity is not None))
        gauge("gap_paper_left_out", sum(m is None for m in marks.values()))
        gauge("gap_paper_max_drawdown_ratio", self.max_dd)
        gauge("gap_paper_positions", len(bot.positions))
        gauge("gap_paper_closed", self.events["close"] + self.events["flatten"])
        gauge("gap_paper_excluded", 0)
        gauge("gap_paper_realized_usd", self.net)
        if equity is not None:
            gauge("tbf_bot_equity_usd", equity)
            gauge("tbf_bot_return_ratio", equity / CAPITAL_USD - 1)
            gauge("tbf_bot_drawdown_ratio", 1 - equity / self.peak)
            gauge("gap_paper_open_pnl_usd", sum(m[1] for m in marks.values()))

        desc = f"複数市場の指値と成行を他市場でヘッジ（片側上限 {bot.cfg.order_usd:,.0f} USD）"
        out.metric("tbf_bot_info", "Strategy", "gauge", [({**LABELS, "description": desc}, 1)])
        for key in ("closed", "net", "flatten"):
            out.metric(f"multigap_method_{key}", "Paper totals by entry method.", "gauge",
                       [({**LABELS, "method": label}, self.methods[k][key]) for k, label in METHODS.items()])
        out.metric("tbf_trade_closed_timestamp_seconds", "Last 30 exits.", "gauge", list(self.history))
        self.positions(out, marks)
        self.orders(out, now)

    def positions(self, out, marks):
        quantities, legs, opened, prices, pnl, gaps = [], [], [], [], [], []
        for symbol, p in self.runtime.bot.positions.items():
            labels = {**LABELS, "instrument": symbol}
            market = {**LABELS, "market": symbol}
            qty = p.side * p.qty
            quantities.append((labels, qty))
            legs.append(({**market, "venue": p.entry.venue, "leg": "entry"}, qty))
            if p.hedge:
                legs.append(({**market, "venue": p.hedge.venue, "leg": "hedge"}, -qty))
            path = route(p.mode, p.entry.venue, p.hedge.venue if p.hedge else "未ヘッジ")
            opened.append(({**labels, "side": "long" if p.side > 0 else "short",
                            "entry": price_text(p.price), "route": path}, p.opened / 1000))
            if marks[symbol] is not None:
                price, net, gap = marks[symbol]
                prices.append((labels, price))
                pnl.append((labels, net))
                if gap is not None:
                    gaps.append(({**market, "basis": "book"}, gap))
        for name, rows in (
            ("tbf_bot_position_qty", quantities), ("gap_paper_position_qty", legs),
            ("tbf_bot_position_opened_timestamp_seconds", opened),
            ("tbf_bot_position_price", prices), ("tbf_bot_position_unrealized_usd", pnl),
            ("gap_paper_remaining_gap_ratio", gaps),
        ):
            out.metric(name, name, "gauge", rows)

    def orders(self, out, now):
        bot = self.runtime.bot
        count, rows = 0, []
        for m, orders in bot.orders.items():
            for order in orders:
                if not order.start <= now < order.end:
                    continue
                q = bot.fresh(m, now)
                for side, price in (("buy", order.buy), ("sell", order.sell)):
                    if not price:
                        continue
                    count += 1
                    if q:
                        ratio = q.bid / price if side == "buy" else price / q.ask
                        symbol = f"{m.symbol.removesuffix('USDT')} @{m.venue}"
                        rows.append(({**LABELS, "symbol": symbol, "side": side}, round((ratio - 1) * BP, 2)))
        out.metric("gap_paper_orders", "Resting orders.", "gauge", [(LABELS, count)])
        out.metric("gap_paper_order_distance_bps", "Distance to active orders.", "gauge", rows)
