"""python3 -m tbf.redeempaper {once,run,report,replay}"""
import argparse
import asyncio
import fcntl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from tbf.promtext import serve

from .book import Book, utc
from .chain import Block, ROUTES, observe
from .history import samples


def scan(book, networks):
    states = book.states()
    failed = False

    def fetch(net):
        return observe(Block(net), states)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {net: pool.submit(fetch, net) for net in networks}
        for net, job in jobs.items():
            try:
                ticks = job.result()
                if any(not -10 <= time.time() - t.ts <= 60 for t in ticks):
                    raise ValueError("応答の待ち時間で見積もりが失効")
            except Exception as exc:
                ts = int(time.time())
                message = f"{type(exc).__name__} {str(exc)[:160]}"
                book.fault(net, ts, message, ROUTES[net])
                print(utc(ts), net, message, file=sys.stderr, flush=True)
                failed = True
                continue
            for tick in ticks:
                print(book.record(tick), flush=True)
                if tick.reason.startswith("読取失敗"):
                    failed = True
    return not failed


async def run(book, cycles, port=None):
    snapshot = [book.metrics()]
    server = await serve(port, lambda: snapshot[0]) if port else None
    try:
        return await loop(book, cycles, snapshot)
    finally:
        if server:
            server.close()
            await server.wait_closed()


async def loop(book, cycles, snapshot):
    # Sleep by network. A Stata recheck should not have to wait for Ethereum.
    due = dict.fromkeys(ROUTES, 0.0)
    count = 0
    while cycles is None or count < cycles:
        await asyncio.sleep(max(0, min(due.values()) - time.monotonic()))
        start = time.monotonic()
        nets = [n for n in due if due[n] <= start]
        ok = await asyncio.to_thread(scan, book, nets)
        snapshot[0] = book.metrics()
        count += 1
        if count == cycles:
            return 0 if ok else 1
        for net in nets:
            delay = 24
            if net == "arbitrum" and book.states()["Stata"].signal:
                delay = 2
            if net == "ethereum" and book.states()["weETH"].signal:
                delay = 5
            due[net] = max(start + delay, time.monotonic() + 1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="公開データで償還裁定をペーパー取引。実注文機能なし。")
    sub = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (("once", "1回だけ観測・保存"), ("run", "観測を継続"), ("report", "台帳を集計")):
        cmd = sub.add_parser(action, help=help_text)
        cmd.add_argument("--db", type=Path, default=Path("data/redeempaper.sqlite"))
        if action == "run":
            cmd.add_argument("--cycles", type=int, help="指定した回数で終了")
            cmd.add_argument("--metrics-port", type=int, help="127.0.0.1 only")
    sub.add_parser("replay", help="急落時の保存標本をメモリ上で再生")
    args = parser.parse_args(argv)
    if args.action == "replay":
        print("PAPER REPLAY | 選択済みの過去標本。現在の台帳には保存しません。")
        with closing(Book()) as book:
            for tick in samples():
                print(book.record(tick))
            print(book.report(latest=False))
        return 0
    if args.action == "report":
        if not args.db.exists():
            parser.error("台帳がありません。once または run で観測してください。")
        with closing(Book(args.db)) as book:
            print(book.report())
        return 0
    if args.action == "run" and args.cycles is not None and args.cycles < 1:
        parser.error("--cycles は正の整数")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with Path(str(args.db.resolve()) + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("同じ台帳で観測中です")
        print("PAPER | 発注なし |", args.db, flush=True)
        with closing(Book(args.db)) as book:
            try:
                return asyncio.run(run(book, 1 if args.action == "once" else args.cycles,
                                       getattr(args, "metrics_port", None)))
            except KeyboardInterrupt:
                return 0


if __name__ == "__main__":
    sys.exit(main())
