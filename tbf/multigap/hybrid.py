"""python -m tbf.multigap.hybrid run --seconds 60"""
import argparse
import asyncio
import fcntl
import logging
import math
from pathlib import Path
from urllib.parse import quote

from tbf import promtext

from . import feeds, paradex
from .metrics import Metrics
from .streams import ms, stream
from .bbo import run_books
from .feeds import Market
from .feeds import Quote
from .portfolio import Ledger, Portfolio, Settings


def increments(v):
    get = feeds.get
    if v == "reya":
        return {x["symbol"]: float(x["tickSize"])
                for x in get(feeds.REYA + "perpMarketDefinitions")}
    if v == "nado":
        return {str(x["product_id"]): int(x["price_increment_x18"]) / 1e18
                for x in get(feeds.NADO + "symbols")["data"]["symbols"].values()}
    if v == "edgex":
        return {str(x["contractId"]): float(x["tickSize"])
                for x in get(feeds.EDGE + "meta/getMetaData")["data"]["contractList"]}
    if v == "extended":
        return {x["name"]: float(x["tradingConfig"]["minPriceChange"])
                for x in get(feeds.EXT)["data"]}
    if v == "paradex":
        return {x["symbol"]: float(x["price_tick_size"])
                for x in get(paradex.API + "markets?asset_kind=PERP")["results"]}
    raise ValueError(v)


def load_group(v, refs, rules):
    group, rejected = paradex.discover(refs) if v == "paradex" else feeds.markets(v, refs)
    if not group:
        raise ValueError(f"{v} 対象市場なし")
    ticks = {}
    if rules:
        sizes = increments(v)
        for sym in rules:
            matches = [m for m in group.values() if m.symbol == sym]
            if len(matches) != 1:
                raise ValueError(f"{v} 指値銘柄を特定できません {sym}")
            m = matches[0]
            tick = sizes[m.key] / m.units
            if not 0 < tick < math.inf:
                raise ValueError(f"{m} tick size")
            ticks[m] = tick
    logging.info("%s 対象 %d 指値 %d 単位・価格の不一致 %s", v, len(group), len(ticks), rejected)
    return group, ticks


async def discover(cfg):
    refs = await asyncio.to_thread(feeds.binance)
    venues = [v for v in cfg.fees if v != "binance"]
    results = await asyncio.gather(*(asyncio.to_thread(load_group, v, refs, cfg.maker.get(v))
                                     for v in venues))
    groups = {v: group for v, (group, _) in zip(venues, results)}
    ticks = {m: t for _, sizes in results for m, t in sizes.items()}
    symbols = {m.symbol for group in groups.values() for m in group.values()}
    groups["binance"] = {s: Market("binance", s, s) for s in sorted(symbols)}
    return groups, ticks


class Runtime:
    def __init__(self, bot, groups):
        self.bot = bot
        self.groups = groups
        self.seen = set()
        self.last_step = 0
        self.metrics = None

    def quote(self, symbol, q):
        m = self.groups["binance"][symbol]
        self.seen.add(m)
        self.bot.book(m, q)

    def book(self, m, ts, bid, bq, ask, aq):
        self.seen.add(m)
        self.bot.book(m, Quote(ts, ms(), bid, ask, bq, aq))

    def trade(self, t, now):
        self.bot.counts["trades." + t.market.venue] += 1
        self.bot.trade(t, now)

    def reset_reference(self, chunk):
        for sym in chunk:
            self.bot.reset(self.groups["binance"][sym])

    def streams(self):
        groups, bot = self.groups, self.bot
        dex = {v: g for v, g in groups.items() if v in feeds.WS}
        if dex:
            yield run_books(dex, self.book, bot.reset)
        if "paradex" in groups:
            yield paradex.run(groups["paradex"], bot.cfg.maker.get("paradex", {}),
                               self.book, bot.reset, self.trade)
        for v, group in dex.items():
            keys = [k for k, m in group.items() if m in bot.ticks]
            for i in range(0, len(keys), 50):
                makers = {k: group[k] for k in keys[i:i + 50]}
                yield stream(self, v, feeds.WS[v], makers)
        symbols = list(groups["binance"])
        for i in range(0, len(symbols), 40):
            chunk = symbols[i:i + 40]
            url = "wss://fstream.binance.com/public/stream?streams=" + "/".join(
                quote(s.lower(), safe="") + "@bookTicker" for s in chunk)
            yield stream(self, "binance", url, {}, chunk, lambda c=chunk: self.reset_reference(c))

    def status(self):
        now = ms()
        for v, group in self.groups.items():
            seen = sum(m in self.seen for m in group.values())
            fresh = sum(self.bot.fresh(m, now) is not None for m in group.values())
            logging.info("%s 板の受信 %d/%d 現在有効 %d", v, seen, len(group), fresh)

    async def manage(self):
        flush, status = ms()+5000, ms()+60_000
        while True:
            now = ms()
            self.bot.step(now)
            self.last_step = now
            if now >= flush:
                self.bot.ledger.flush(self.bot.counts)
                if self.metrics:
                    self.metrics.sample(now)
                flush = now+5000
            if now >= status:
                self.status()
                status = now+60_000
            await asyncio.sleep(.025)


async def run(cfg, ledger, seconds, metrics_port=None):
    groups, ticks = await discover(cfg)
    bot = Portfolio(cfg, ledger, ticks)
    for p in bot.positions.values():
        for m in (p.entry, p.hedge):
            if m and groups[m.venue].get(m.key) != m:
                raise ValueError(f"未決済銘柄を再確認できません {m}")
    for m in ticks:
        bot.counts[f"quoted.{m.venue}.{m.symbol}"] += 0
    rt = Runtime(bot, groups)
    server = None
    if metrics_port:
        metrics = Metrics(rt)
        server = await promtext.serve(metrics_port, lambda: metrics.render(ms()))
        rt.metrics = metrics
        logging.getLogger(__package__).addHandler(metrics.errors)
    tasks = [asyncio.create_task(rt.manage())]
    tasks.extend(asyncio.create_task(coro) for coro in rt.streams())
    try:
        done, _ = await asyncio.wait(tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
            raise RuntimeError("配信が終了しました")
    finally:
        if server:
            logging.getLogger(__package__).removeHandler(metrics.errors)
            server.close()
            await server.wait_closed()
        rt.status()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        ledger.flush(bot.counts)


def main():
    parser = argparse.ArgumentParser(description="指値＋成行の複数取引所 paper")
    parser.add_argument("command", choices=("run", "report", "markets", "check"))
    parser.add_argument("--config", default="multigap-hybrid.toml")
    parser.add_argument("--db", type=Path, default=Path("data/multigap/hybrid.sqlite"))
    parser.add_argument("--seconds", type=int)
    parser.add_argument("--pairs", action="store_true", help="銘柄とヘッジ先ごとに決済損益を表示")
    parser.add_argument("--metrics-port", type=int)
    args = parser.parse_args()
    if args.metrics_port is not None and not 1 <= args.metrics_port <= 65535:
        parser.error("invalid metrics port")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.command == "report":
        if not args.db.is_file():
            parser.error("記録ファイルがありません")
        Ledger(args.db).report(args.pairs)
        return
    cfg = Settings.read(args.config)
    if args.command == "check":
        import websockets
        Portfolio(cfg, Ledger(":memory:"), {})
        print("multigap paper config OK, websockets", websockets.__version__)
        return
    if args.command == "markets":
        groups, ticks = asyncio.run(discover(cfg))
        for group in groups.values():
            for m in group.values():
                print(m.venue, m.key, m.symbol, m.units, ticks.get(m, "-"))
        return
    if args.seconds is not None and args.seconds <= 0:
        parser.error("--seconds は正の整数です")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with open(str(args.db) + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("同じ DB の bot がすでに実行中です")
        ledger = Ledger(args.db)
        try:
            asyncio.run(run(cfg, ledger, args.seconds, args.metrics_port))
        except KeyboardInterrupt:
            pass
        ledger.report(args.pairs)


if __name__ == "__main__":
    main()
