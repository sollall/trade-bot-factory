"""python3 -m tbf.cbrspaper {once,run,report}"""
import argparse
import asyncio
import fcntl
import time
from contextlib import closing
from http.client import HTTPException
from pathlib import Path

from tbf.promtext import serve
from . import market
from .book import Book


async def observe(book, cycles, port):
    server = await serve(port, lambda: book.metrics(int(time.time()))) if port else None
    try:
        count = 0
        while True:
            start = time.monotonic()
            now = int(time.time())
            history = {}
            try:
                if book.window(now) is None:
                    history = await asyncio.to_thread(market.history, now)
                s = await asyncio.to_thread(market.snapshot)
            except (OSError, HTTPException, ValueError, LookupError, TypeError, ArithmeticError) as exc:
                action = book.record(int(time.time()), history, error=f"{type(exc).__name__} {str(exc)[:120]}")
            else:
                action = book.record(s.ts, history, s)
            print(book.report(), flush=True)
            count += 1
            if cycles == count:
                return int(action == "ERROR")
            await asyncio.sleep(max(1, start + 60 - time.monotonic()))
    finally:
        if server:
            server.close()
            await server.wait_closed()


def main(argv=None):
    parser = argparse.ArgumentParser(description="CBRS 公開板でペーパー取引。発注機能なし")
    parser.add_argument("action", choices=["once", "run", "report"])
    parser.add_argument("--db", type=Path, default=Path("data/cbrspaper.sqlite"))
    parser.add_argument("--metrics-port", type=int)
    parser.add_argument("--cycles", type=int)
    args = parser.parse_args(argv)
    if args.action == "report":
        if not args.db.exists():
            parser.error("未作成の台帳です")
        with closing(Book(args.db)) as book:
            print(book.report())
        return 0
    if args.cycles is not None and args.cycles < 1:
        parser.error("--cycles は正の整数")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with Path(str(args.db.resolve()) + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("同じ台帳で観測中です")
        with closing(Book(args.db)) as book:
            try:
                return asyncio.run(observe(book, 1 if args.action == "once" else args.cycles, args.metrics_port))
            except KeyboardInterrupt:
                return 0


if __name__ == "__main__":
    raise SystemExit(main())
