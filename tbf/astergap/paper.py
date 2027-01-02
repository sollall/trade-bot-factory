"""Paper strategy. Never authenticate, sign or transmit orders."""

import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from tbf.astergap.markets import Rules
from tbf.pdxgap.book import Book
from tbf.pdxgap.broker import HedgeFill, PaperBroker
from tbf.pdxgap.market import BUY, MarketData, Scheduler
from tbf.pdxgap.strategy import EXIT, Engine

BOOK_MS = 5000
HEDGE_MS = 2000
MARK_MS = 5000
INVALID = {
    "restarted",
    "trade_gap_while_open",
    "funding_unknown",
    "hedge_retried",
    "hedge_below_step",
    "feed_gap",
    "late_fill",
}


def fresh(book: Book, t: int, age: int) -> bool:
    return book.ok and book.t is not None and 0 <= t - book.t <= age


@dataclass
class DepthBroker(PaperBroker):
    can_reduce: Callable[[str, int, float], bool] = field(kw_only=True)
    maker_venue: str = "aster"
    rules: dict[str, Rules] = field(default_factory=dict)
    depth: dict[str, Book] = field(default_factory=dict)
    mark_time: dict[tuple[str, str], int] = field(default_factory=dict)

    def ready(self, m, t):
        return (
            self.md.trades_ok.get(m)
            and fresh(self.md.book(m), t, BOOK_MS)
            and fresh(self.depth[m], t, HEDGE_MS)
            and all(
                t - self.mark_time.get((v, m), -MARK_MS - 1) <= MARK_MS for v in (self.maker_venue, "binance")
            )
        )

    def _apply_set(self, t, info, role, side, price, qty, post_only):
        m = info.pdx
        rule, mark = self.rules[m], self.md.marks.get(m, 0)
        reason = None
        if not self.ready(m, t) or self.md.ref_price(info, t, self.cfg.max_ref_age_sec * 1000) is None:
            reason = "stale"
        elif not rule.min_qty <= qty <= rule.max_qty or qty * price < info.min_notional:
            reason = "size"
        elif not rule.lower * mark <= price <= rule.upper * mark:
            reason = "price_band"
        if reason:
            self._apply_cancel(t, m, role)
            self._on_reject(m, role, reason)
            return
        super()._apply_set(t, info, role, side, price, qty, post_only)

    def hedge(self, info, side, qty, at):
        # Never use a book received after the simulated hedge time on a late trade.
        super().hedge(info, side, qty, max(at, self.sched.now))

    def _apply_hedge(self, t, info, side, qty):
        m = info.pdx
        book, rule = self.depth[m], self.rules[m]
        reason = ""
        if not fresh(book, t, HEDGE_MS):
            reason = "stale"
        else:
            levels = book.asks if side == BUY else book.bids
            remaining, value = qty, 0.0
            used = {}
            for px in sorted(levels, reverse=side != BUY):
                take = min(levels[px], remaining)
                if take > 0:
                    used[px] = take
                    value += take * px
                    remaining -= take
                if remaining < info.bn_step * 1e-6:
                    break
            if remaining >= info.bn_step * 1e-6:
                reason = "thin"
            elif not rule.bn_min_qty <= qty <= rule.bn_max_qty:
                reason = "size"
            elif value < rule.bn_min_usd:
                # Binance USD-M exempts reduce-only orders from MIN_NOTIONAL (-4164).
                if self.can_reduce(m, side, qty):
                    self.counters.add("hedge_reduce_only")
                else:
                    reason = "size"
        if reason:
            self.counters.add("hedge_" + reason)
            self._on_hedge(HedgeFill(m, side, qty, 0.0, 0.0, t, ok=False, reason=reason))
            return
        for px, taken in used.items():
            levels[px] -= taken
        self.counters.add("hedges")
        self._on_hedge(HedgeFill(m, side, qty, value / qty, self.cfg.fees.bn_taker, t))


class AsterEngine(Engine):
    maker_venue = "aster"
    paper_account = False

    def __init__(self, cfg, rules, now, **hooks):
        if cfg.mode != "paper" or cfg.after_max_hold != "keep":
            raise ValueError("supports paper/keep only")
        md, sched = MarketData(), Scheduler(now)
        broker = DepthBroker(
            cfg, md, sched, maker_venue=self.maker_venue, rules=rules, depth={m: Book() for m in rules},
            can_reduce=self._can_reduce,
        )
        super().__init__(cfg, md, broker, sched, **hooks)
        self.set_markets([r.info for r in rules.values()])
        self.funding = {}
        self.trade_ids = {}
        self.coverage = Counter()
        # Raw displayed depth before this simulation consumes any of it.
        self.display_usd = {}
        self.samples = Counter()
        self.covered = Counter()
        self.start(now)

    def _grid(self):
        # Count markets with at least one resting entry, not the number of replacements.
        for m, info in self.markets.items():
            if (
                self.tradable(m) is None
                and self.md.ref_price(info, self.sched.now, self.cfg.max_ref_age_sec * 1000) is not None
            ):
                self.samples[m] += 1
                if self.display_usd[m] >= self.cfg.order_usd:
                    self.covered[m] += 1
            if any((m, role) in self.broker.orders for role in ("entry_buy", "entry_sell")):
                self.coverage[m] += 1
        super()._grid()

    def _new_episode(self, f):
        ep = super()._new_episode(f)
        if any((v, f.market) not in self.funding for v in (self.maker_venue, "binance")):
            ep.flag("funding_unknown")
        return ep

    def tradable(self, m):
        reason = super().tradable(m)
        if reason:
            return reason
        if not self.broker.ready(m, self.sched.now):
            return "stale"
        if abs(self.md.pdx_mark_ratio(self.markets[m]) - 1) > self.cfg.ratio_bad:
            return "ratio"
        return None

    def _place_exit(self, info, ep, ref, g):
        if ref is None or not self.broker.ready(info.pdx, g):
            self._cancel(info.pdx, EXIT, g)
            return
        super()._place_exit(info, ep, ref, g)

    def _can_reduce(self, m, side, qty):
        # Split exits may have several hedges in flight. Check the filled position
        # at execution, never the net pending quantity, and do not cross through zero.
        ep = self.episodes.get(m)
        return (
            self.maker_venue == "aster"
            and ep is not None
            and ep.pdx_pos == 0
            and 0 < qty <= -side * ep.bn_pos
        )

    def _rehedge(self, m, at):
        ep = self.episodes.get(m)
        if ep and 0 < abs(ep.pdx_pos) <= self.markets[m].bn_step / 2:
            ep.flag("hedge_below_step")
        super()._rehedge(m, at)

    def on_hedge(self, h):
        if not h.ok and h.market in self.episodes:
            self.episodes[h.market].flag("hedge_" + h.reason)
        super().on_hedge(h)
        # If a pending hedge failed after the Aster leg flattened, both legs can be flat.
        if not h.ok and h.market in self.episodes:
            self._maybe_done(h.market)
            if self.outbox:
                self._commit()

    def episode_record(self, ep, closed_at=None):
        row = super().episode_record(ep, closed_at)
        row["pnl_excluded"] |= bool(INVALID.intersection(ep.flags))
        return row

    def left_out(self, ep):
        # The closing record excludes these too, so the account never counts them.
        return super().left_out(ep) or bool(INVALID.intersection(ep.flags))

    def account_mark(self, ep, now):
        # The diagnostic ledger also shows flagged legs. Only eligible, fresh marks
        # enter the paper account, using the same exclusions as the closing record.
        if self.left_out(ep) or not self.broker.ready(ep.market, now):
            return None
        q = self.md.bn_quote(ep.market)
        if not q or not 0 < q.bid <= q.ask or not self.md.marks.get(ep.market, 0) > 0:
            return None
        value = self.unrealized(ep)
        return value if value is not None and math.isfinite(value) else None

    def disconnect(self, t):
        self.counters.add("feed_disconnects")
        self.on_trades_down(list(self.markets), t)
        self.broker.orders.clear()
        self.broker.closed.clear()
        self.placed.clear()
        self.md.bn_last.clear()
        self.broker.mark_time.clear()
        for m in self.markets:
            self.md.book(m).invalidate()
            self.broker.depth[m].invalidate()
            self.md.clear_bn_quotes(m)
        for ep in self.episodes.values():
            ep.flag("feed_gap")
        self._commit()

    def _mark(self, venue, m, d, t):
        key = venue, m
        price = float(d["p"])
        self.broker.mark_time[key] = t
        if venue == self.maker_venue:
            self.md.marks[m] = price
            # Funding is settled by the scheduler, independently of the Paradex index.
            self.md.pdx_funding_index[m] = 0.0
        else:
            self.md.bn_premium[m] = {"markPrice": price}
        due = int(d.get("T") or 0)
        if due > t and d.get("r") not in (None, ""):
            if key not in self.funding or self.funding[key][0] != due:
                if key in self.funding and m in self.episodes:
                    self.episodes[m].flag("funding_unknown")
                self.sched.at(due, self._settle, key, due)
            self.funding[key] = (due, t, float(d.get("funding_px", price)), float(d["r"]))
        elif due == 0 and m in self.episodes and key not in self.funding:
            self.episodes[m].flag("funding_unknown")

    def _settle(self, key, due):
        venue, m = key
        if key not in self.funding or self.funding[key][0] != due:
            return
        _, seen, price, rate = self.funding.pop(key)
        ep = self.episodes.get(m)
        if ep:
            if due - seen > MARK_MS:
                ep.flag("funding_unknown")
            elif venue == self.maker_venue:
                ep.funding_pdx -= price * rate * ep.pdx_pos
            else:
                ep.funding_bn -= price * rate * ep.bn_pos
            self._commit()

    def frame(self, venue, d, t):
        self.advance(t)
        m, kind = d["s"], d["e"]
        if m not in self.markets:
            return
        if not -500 <= t - int(d["E"]) <= 2000:
            self.counters.add("stale_events")
            if m in self.episodes:
                self.episodes[m].flag("feed_gap")
            return
        self.counters.add(venue + "_" + kind)
        if kind == "markPriceUpdate":
            self._mark(venue, m, d, t)
        elif kind == "depthUpdate":
            book = self.md.book(m) if venue == self.maker_venue else self.broker.depth[m]
            seq = int(d["u"])
            if book.seq is not None and seq <= book.seq:
                return
            bids, asks = [[(float(p), float(q)) for p, q in d[k] if float(q) > 0] for k in ("b", "a")]
            if not bids or not asks or max(bids)[0] >= min(asks)[0]:
                book.invalidate()
                return
            book.snapshot(bids, asks, seq, t)
            if venue == "binance":
                self.display_usd[m] = min(sum(p * q for p, q in side) for side in (bids, asks))
                self.md.set_bn_quote(m, t, *max(bids), *min(asks))
        elif kind == "aggTrade":
            key = venue, m
            number, created, px = int(d["a"]), int(d["T"]), float(d["p"])
            if venue != "hyperliquid":
                if self.trade_ids.get(key, -1) >= number:
                    return
                self.trade_ids[key] = number
            if not 0 <= t - created <= 2000:
                self.counters.add("late_trades")
                if m in self.episodes:
                    self.episodes[m].flag("feed_gap")
                return
            if venue == "binance":
                self.md.add_bn_trade(m, t, created, px)
            elif fresh(self.md.book(m), t, BOOK_MS):
                self.last_trade[m] = (created, px)
                self.broker.on_pdx_trade(
                    m, created, "SELL" if d["m"] else "BUY", px, float(d["q"]), "FILL", None
                )
            else:
                self.counters.add("trades_without_book")
                if m in self.episodes:
                    self.episodes[m].flag("feed_gap")
