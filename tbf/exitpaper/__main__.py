"""Standalone paper ledgers. One process and one database per study."""
import argparse
import asyncio
import fcntl
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from tbf.promtext import serve
from tbf.redeempaper.book import utc
from tbf.redeempaper.chain import Block
from tbf.redeempaper.engine import DAY, UNIT

from . import alusd, metrics, rotation


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS samples (
          height INTEGER PRIMARY KEY, ts INTEGER, hash TEXT, event TEXT,
          body TEXT, state TEXT);
        CREATE INDEX IF NOT EXISTS by_time ON samples(ts);
        CREATE TABLE IF NOT EXISTS failures(ts INTEGER, reason TEXT);
    """)


def latest(db):
    row = db.execute("SELECT height,ts,state FROM samples ORDER BY height DESC LIMIT 1").fetchone()
    return (row[0], row[1], json.loads(row[2])) if row else (0, 0, {})


def verify(b):
    header = b.read("eth_getBlockByNumber", [hex(b.height), False])
    if header["hash"] != b.hash or not -10 <= time.time() - b.ts <= 120:
        raise ValueError("stale or reorganized block")


def window(b, last_ts, state):
    """Sample at 15:30 UTC and T+1. Outside the window collect diagnostics only."""
    start = b.ts // DAY * DAY + 15 * 3600 + 1800
    if start <= b.ts < start + 120:
        if last_ts < start:
            while True:
                prev = Block("ethereum", b.height - 1)
                if prev.ts < start:
                    return b, "DAILY"
                b = prev
        if state.get("daily"):
            h = state["daily"]["height"] + 1
            if b.height >= h:
                return Block("ethereum", h), "RECHECK"
    if not last_ts or b.ts - last_ts >= 900:
        return b, "QUOTE"
    return b, None


def scan(db, model):
    last, ts, state = latest(db)
    block = Block("ethereum")
    if block.height <= last or block.ts <= ts:
        return
    if model == "rotation":
        if state.get("signal") and block.height < state["signal"] + rotation.CONFIRM:
            return
        row = rotation.quote(block, state)
        if state.get("signal"):
            h = state["signal"]
            if (block.ts - ts > 120 or
                    block.read("eth_getBlockByNumber", [hex(h), False])["hash"] != state["signal_hash"]):
                state.pop("signal")
        position = state.get("position")
        event = rotation.advance(state, row)
        if event == "OPEN":
            state["position"]["hash"] = block.hash
        if event == "CLOSE":
            entry = block.read("eth_getBlockByNumber", [hex(position["height"]), False])
            if entry["hash"] != position["hash"]:
                raise ValueError("entry block reorganized, review pending position")
        if event == "SIGNAL":
            state["signal_hash"] = block.hash
        if not state.get("signal"):
            state.pop("signal_hash", None)
    else:
        block, event = window(block, ts, state)
        if not event:
            return
        row = alusd.quote(block)
        if event == "DAILY":
            state["daily"] = dict(height=block.height, hash=block.hash,
                                  pass4=row["pass4"], pass2=row["pass2"])
        elif event == "RECHECK":
            daily = state.pop("daily")
            header = block.read("eth_getBlockByNumber", [hex(block.height), False])
            if header["parentHash"] != daily["hash"]:
                raise ValueError("orphaned daily quote")
            row.update(confirmed4=daily["pass4"] and row["pass4"],
                       confirmed2=daily["pass2"] and row["pass2"])
        else:
            state.pop("daily", None)
    verify(block)
    with db:
        db.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)",
                   (block.height, block.ts, block.hash, event, json.dumps(row), json.dumps(state)))
        db.execute("""DELETE FROM samples WHERE ts < ? AND event IN
                      ('SKIP','BLOCKED','WAIT','REARM','QUOTE')""", (block.ts - 30 * DAY,))
        db.execute("DELETE FROM failures WHERE ts < ?", (block.ts - 30 * DAY,))
    print(utc(block.ts), model, block.height, event, json.dumps(row), flush=True)


def report(db, model):
    print("PAPER", model)
    if model == "rotation":
        rows = db.execute("SELECT body FROM samples WHERE event='CLOSE'")
        values = [json.loads(x)["pnl_wei"] for (x,) in rows]
        print(f"Closed {len(values)} | vs holding {sum(values) / UNIT:+.8f} stETH")
    else:
        print("Quotes only. Amounts in micro-USDC. Repeated inventory, no cumulative profit.")
        for ts, body in db.execute("SELECT ts,body FROM samples WHERE event='RECHECK' ORDER BY ts DESC LIMIT 3"):
            print(utc(ts), "RECHECK", body)
    for ts, height, event, body, state in db.execute(
            "SELECT ts,height,event,body,state FROM samples ORDER BY height DESC LIMIT 1"):
        print(utc(ts), height, event, body, state)
    for ts, reason in db.execute("SELECT ts,reason FROM failures ORDER BY ts DESC LIMIT 1"):
        print(utc(ts), "last error", reason)


def delay(model, now, state):
    if model == "rotation":
        return 5 if state.get("signal") else 24
    delta = 15 * 3600 + 1800 - now % DAY
    if -120 <= delta <= 15:
        return 10
    return min(900, delta % DAY)


async def run(args, db, path):
    server = None
    if args.metrics_port:
        server = await serve(args.metrics_port, lambda: metrics.render(path, args.model))
    try:
        while True:
            try:
                await asyncio.to_thread(scan, db, args.model)
            except (ValueError, RuntimeError, OSError, KeyError, IndexError, TypeError, OverflowError) as exc:
                message = f"{type(exc).__name__}: {str(exc)[:200]}"
                print(utc(time.time()), args.model, message, flush=True)
                with db:
                    db.execute("INSERT INTO failures VALUES (?,?)", (int(time.time()), message))
                if args.action == "once":
                    return 1
                await asyncio.sleep(30)
                continue
            if args.action == "once":
                return 0
            await asyncio.sleep(delay(args.model, time.time(), latest(db)[2]))
    finally:
        if server:
            server.close()
            await server.wait_closed()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", choices=["rotation", "alusd"])
    parser.add_argument("action", choices=["once", "run", "report"])
    parser.add_argument("--dir", type=Path, default=Path("data/exitpaper"))
    parser.add_argument("--metrics-port", type=int, help="127.0.0.1 only")
    args = parser.parse_args()
    path = args.dir / (args.model + ".sqlite")
    if args.action == "report":
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            report(db, args.model)
        return
    args.dir.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock, closing(sqlite3.connect(path, check_same_thread=False)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        initialize(db)
        return asyncio.run(run(args, db, path))


if __name__ == "__main__":
    raise SystemExit(main())
