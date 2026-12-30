"""Standalone Binance public-data paper runner. No authenticated endpoints."""

import argparse
import asyncio
import fcntl
import json
import logging
import math
import re
import time
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path

from tbf.promtext import Lines, serve
from tbf.delistwatch.announce import (
    FUTURES_ONLY,
    SPOT_DELIST,
    detail_url,
    list_url,
    parse_detail,
    parse_list,
    regex_verdict,
)

from .metrics import detail
from .strategy import (
    HOUR,
    MIN,
    WINDOW,
    additions,
    enter,
    first_pump,
    initial,
    metrics,
    update,
)

logger = logging.getLogger(__name__)
FUT = "https://fapi.binance.com/fapi/v1/"
SPOT = "https://data-api.binance.vision/api/v3/klines"


def now_ms():
    return time.time_ns() // 1_000_000


def read(url, **args):
    if args:
        url += "?" + urllib.parse.urlencode(args)
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "lang": "en"}
    )
    with urllib.request.urlopen(req, timeout=6) as reply:
        return reply.read()


def api(url, **args):
    return json.loads(read(url, **args))


def articles(cat, since):
    for page in range(1, 21):
        batch = parse_list(200, read(list_url(page, 50).replace("=161", f"={cat}")))
        if not batch:
            raise ValueError("empty announcement feed")
        yield from (a for a in batch if a.release_ms >= since)
        if min(a.release_ms for a in batch) <= since or len(batch) < 50:
            return
    raise ValueError("announcement history incomplete")


def watch(now, errors=None):
    tags = {}
    for a in articles(49, now - WINDOW):
        coins, rejected = additions(a.title)
        if rejected:
            logger.error("unrecognised tag title: %s", a.title)
            if errors is not None:
                errors.append("tag_title")
        for coin in coins:
            sym = coin + "USDT"
            tags[sym] = max(tags.get(sym, 0), a.release_ms)
    return tags


@lru_cache(maxsize=64)
def futures_symbols(code):
    text = parse_detail(200, read(detail_url(code)))
    return set(re.findall(r"\b[A-Z0-9]{1,20}USDT\b", text))


# Same rule as the backtest: any "Will Delist X on <date>" title (spot,
# margin and loans, ...) ends the waiting window for X. Positions are only
# closed by spot or futures delistings.
BLOCK_RE = re.compile(r"Will Delist (.+?) on (20\d\d-\d\d-\d\d)")


def blocks(title):
    m = BLOCK_RE.search(title)
    if not m or "Leveraged" in title:
        return []
    names = [s.strip() for s in re.split(r", | and | & ", m[1])]
    return [s + "USDT" for s in names if re.fullmatch(r"[A-Z0-9]{1,12}", s)]


def delists(since):
    """Return (close, block): symbols to close, symbols not to enter."""
    out, block = {}, {}
    for a in articles(161, since):
        for sym in blocks(a.title):
            block.setdefault(sym, a.release_ms)
        verdict = regex_verdict(a.title, "")
        if verdict.kind == SPOT_DELIST:
            for c in verdict.symbols:
                out.setdefault(c + "USDT", a.release_ms)
        elif verdict.kind == FUTURES_ONLY:
            for sym in futures_symbols(a.code):
                out.setdefault(sym, a.release_ms)
    for sym, ms in out.items():
        block.setdefault(sym, ms)
    return out, block


def ticker(sym):
    data = api(FUT + "ticker/price", symbol=sym)
    price = float(data["price"])
    if not 0 < price < math.inf or abs(now_ms() - int(data["time"])) > MIN:
        raise ValueError("invalid or stale quote")
    return price


def minute_bars(sym, start, now):
    while start + MIN <= now:
        part = api(
            FUT + "klines",
            symbol=sym,
            interval="1m",
            startTime=start,
            endTime=now - 1,
            limit=1000,
        )
        if not part or part[0][0] != start:
            raise ValueError("missing futures candles")
        yield from part
        start = part[-1][0] + MIN


def save(path, book):
    metrics(book)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(book, allow_nan=False, indent=2))
    temp.replace(path)


class Runner:
    def __init__(self, path, book):
        self.path, self.book = path, book
        self.scanned = {}
        self.tags = {}
        self.removed = {}
        self.blocked = {}
        self.refresh = self.check_dl = 0
        self.funding = {}
        self.errors = []

    def commit(self, count):
        save(self.path, self.book)
        for record in self.book["history"][count:]:
            logger.info("PAPER %s", record)

    def manage(self, sym):
        p = self.book["positions"][sym]
        now = now_ms()
        stamp, rates = self.funding.get(sym, (0, []))
        if now - stamp >= MIN or stamp // HOUR != now // HOUR:
            try:
                rates = api(
                    FUT + "fundingRate",
                    symbol=sym,
                    startTime=p["funded"] + 1,
                    limit=1000,
                )
                self.funding[sym] = now, rates
            except Exception:
                self.errors.append(f"funding:{sym}")
                logger.exception("funding unavailable %s", sym)
        count = len(self.book["history"])
        price = ticker(sym)
        bars = list(minute_bars(sym, p["next_bar"], now))
        update(self.book, sym, now, price, bars, rates, self.removed.get(sym))
        if sym in self.book["positions"]:
            try:
                mark = float(api(FUT + "premiumIndex", symbol=sym)["markPrice"])
                if 0 < mark < math.inf:
                    p["mark"] = mark
            except Exception:
                self.errors.append(f"mark:{sym}")
                logger.exception("mark price unavailable, using last trade %s", sym)
        self.commit(count)

    def scan(self, sym, tag, now):
        if (
            self.book["used"].get(sym, -1) >= tag
            or sym in self.blocked
            or self.scanned.get(sym) == (tag, now // HOUR)
            # The last candle closes up to a minute before tag + WINDOW is
            # passed; keep scanning briefly so its signal is not dropped.
            or now > tag + WINDOW + MIN
        ):
            return
        bars = api(SPOT, symbol=sym, interval="1h", limit=900)
        trigger = first_pump(bars, tag, now)
        if trigger:
            count = len(self.book["history"])
            if now - trigger >= MIN:
                self.book["used"][sym] = tag
                self.book["history"].append(
                    {"action": "expired", "symbol": sym, "signal": trigger}
                )
            else:
                info = api(FUT + "exchangeInfo")["symbols"]
                if any(
                    i["symbol"] == sym
                    and i["status"] == "TRADING"
                    and i["contractType"] == "PERPETUAL"
                    for i in info
                ):
                    px = ticker(sym)
                    enter(self.book, sym, tag, trigger, now_ms(), px)
                else:
                    self.book["used"][sym] = tag
                    self.book["history"].append(
                        {"action": "no_perp", "symbol": sym, "signal": trigger}
                    )
            self.commit(count)
        self.scanned[sym] = tag, now // HOUR

    def tick(self):
        self.errors.clear()
        self._poll()
        now = now_ms()
        waiting = sorted(
            sym
            for sym, tag in self.tags.items()
            if tag <= now <= tag + WINDOW
            and sym not in self.blocked
            and self.book["used"].get(sym, -1) < tag
        )
        last = self.book.get("poll", {})
        status = {
            "waiting": waiting,
            "tags": {sym: self.tags[sym] for sym in waiting},
            "errors": list(self.errors),
        }
        if now - last.get("time", 0) >= MIN or any(
            last.get(k) != v for k, v in status.items()
        ):
            self.book["poll"] = {**status, "time": now}
            save(self.path, self.book)
            logger.info("PAPER %s", summary(self.book))

    def _poll(self):
        now = now_ms()
        positions = self.book["positions"]
        if now >= self.check_dl:
            try:
                since = min([now - WINDOW] + [p["opened"] for p in positions.values()])
                self.removed, self.blocked = delists(since)
                self.check_dl = now + (30_000 if positions else MIN)
            except Exception:
                self.errors.append("delist")
                logger.exception("delist feed unavailable")
        for sym in list(positions):
            try:
                self.manage(sym)
            except Exception:
                self.errors.append(f"position:{sym}")
                logger.exception("position update failed %s", sym)
        if positions and self.check_dl > now + 30_000:
            self.check_dl = now + 30_000
        if now >= self.refresh:
            self.tags = watch(now, self.errors)
            self.refresh = now + 5 * MIN
        if now >= self.check_dl:
            return
        for sym, tag in self.tags.items():
            try:
                self.scan(sym, tag, now)
            except Exception:
                self.errors.append(f"scan:{sym}")
                logger.exception("scan failed %s", sym)


def summary(book):
    poll = book.get("poll", {})
    stamp = poll.get("time")
    age = (now_ms() - stamp) // 1000 if stamp else None
    return {
        "mode": "paper",
        "poll_age_seconds": age,
        "stale": age is None or age > 180,
        "errors": poll.get("errors", []),
        "waiting": poll.get("waiting", []),
        "positions": book["positions"],
        "capital": book["capital"],
        "closed": sum("pnl" in record for record in book["history"]),
        **metrics(book),
    }


def render_metrics(path, failures):
    # save() が atomic replace したスナップショットだけを読む。
    out = Lines()
    labels = {"mode": "paper", "bot": "monpump"}
    now = now_ms()

    def gauge(name, value):
        out.metric("tbf_bot_" + name, name, "gauge", [(labels, value)])

    out.metric("tbf_bot_info", "Strategy category", "gauge", [({**labels, "category": "急騰追い"}, 1)])
    gauge("errors_1h", sum(n for stamp, n in failures if stamp > now - HOUR))
    if path.exists():
        book = json.loads(path.read_text())
        stamp = book.get("poll", {}).get("time")
        if stamp:
            gauge("running", int(now - stamp <= 180_000))
            gauge("updated_timestamp_seconds", stamp / 1000)
        data = book["metrics"]
        gauge("equity_usd", data["equity"])
        gauge("capital_usd", book["capital"])
        gauge("return_ratio", data["equity"] / book["capital"] - 1)
        gauge("drawdown_ratio", -data["drawdown"])
        if "high_water" in book:  # ほかの bot と同じ形 (Grafana の個別ページの上部は全部の bot で共通)
            gauge("peak_equity_usd", book["high_water"])
        out.metric("tbf_bot_position_qty", "Position size", "gauge", [
            ({**labels, "instrument": sym}, pos["qty"]) for sym, pos in book["positions"].items()
        ])
        detail(out, book, now)
    return out.text()


async def run_monitored(runner, port):
    failures = []
    server = await serve(port, lambda: render_metrics(runner.path, failures))
    async with server:
        while True:
            try:
                await asyncio.to_thread(runner.tick)
                errors = len(runner.errors)
            except Exception:
                logger.exception("cycle failed")
                errors = len(runner.errors) + 1
            now = now_ms()
            failures[:] = [(t, n) for t, n in failures if t > now - HOUR]
            if errors:
                failures.append((now, errors))
            await asyncio.sleep(5 if runner.book["positions"] else 10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--once", action="store_true")
    commands.add_argument(
        "--status",
        action="store_true",
        help="read saved paper account without network access",
    )
    parser.add_argument("--state", type=Path, default=Path("data/monpump/paper.json"))
    parser.add_argument("--capital", type=float, default=1000)
    parser.add_argument("--metrics-port", type=int, default=0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if not math.isfinite(args.capital) or args.capital <= 0:
        parser.error("positive capital required")
    path = args.state
    if args.status:
        if not path.is_file():
            parser.error(f"paper state not found: {path}")
        print(json.dumps(summary(json.loads(path.read_text())), indent=2))
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    with open(str(path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        book = json.loads(path.read_text()) if path.exists() else initial(args.capital)
        runner = Runner(path, book)
        if args.metrics_port and not args.once:
            return asyncio.run(run_monitored(runner, args.metrics_port))
        while True:
            try:
                runner.tick()
                if not path.exists():
                    save(path, book)
            except Exception:
                if args.once:
                    raise
                logger.exception("cycle failed")
            if args.once:
                print(json.dumps(summary(book), indent=2))
                if runner.errors:
                    raise SystemExit(1)
                return
            time.sleep(5 if book["positions"] else 10)


if __name__ == "__main__":
    main()
