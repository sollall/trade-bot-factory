"""Run a local, public-data-only Aster or Hyperliquid paper session with a Binance hedge."""

import argparse
import asyncio
import json
import signal
import time
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from tbf.astergap import hyperliquid
from tbf.astergap.markets import discover, load_config
from tbf.astergap.paper import AsterEngine
from tbf.pdxgap.report import read_episodes
from tbf.pdxgap.state import StateStore

VERSION = "astergap-paper-v1"
VERSIONS = {"aster": VERSION, "hyperliquid": "hlgap-paper-v1"}
SIZES = (1000, 10000)


def now_ms():
    return time.time_ns() // 1_000_000


def streams(markets, maker="aster"):
    def names(*suffixes):
        return "/".join(f"{m.lower()}@{suffix}" for m in markets for suffix in suffixes)

    return [
        (
            maker,
            hyperliquid.URL
            if maker == "hyperliquid"
            else "wss://fstream.asterdex.com/stream?streams="
            + names("aggTrade", "depth5@500ms", "markPrice@1s"),
        ),
        ("binance", "wss://fstream.binance.com/public/stream?streams=" + names("depth20@100ms")),
        ("binance", "wss://fstream.binance.com/market/stream?streams=" + names("aggTrade", "markPrice@1s")),
    ]


def dispatch(engines, venue, data, received):
    # Both scenarios see exactly the same event at the same simulated time.
    for engine in engines:
        engine.frame(venue, data, received)


async def consume(engines, venue, ws, started):
    feed = None
    if venue == "hyperliquid":
        feed = hyperliquid.PublicFeed(engines[0].markets, started)
        await feed.subscribe(ws)
    while True:
        raw = await asyncio.wait_for(ws.recv(), 25)
        received = now_ms()
        msg = json.loads(raw)
        if feed:
            for event in feed.events(msg, received):
                dispatch(engines, venue, event, received)
            if feed.pending and received - started > 20_000:
                raise TimeoutError("missing Hyperliquid subscription acknowledgement")
        elif "data" in msg:
            dispatch(engines, venue, msg["data"], received)
        else:
            raise ValueError(f"{venue}: unexpected public feed response")


async def feeds(engines):
    first = engines[0]
    while True:
        try:
            async with AsyncExitStack() as stack:
                sources = []
                for venue, url in streams(first.markets, first.maker_venue):
                    ws = await stack.enter_async_context(connect(url, open_timeout=10, close_timeout=2))
                    sources.append((venue, ws))
                started = now_ms()
                for e in engines:
                    e.on_trades_up(list(e.markets), started)
                tasks = [asyncio.create_task(consume(engines, v, ws, started)) for v, ws in sources]
                try:
                    await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    t = now_ms()
                    for e in engines:
                        e.disconnect(t)
        except (OSError, WebSocketException, TimeoutError) as exc:
            print(f"再接続待ち {exc}", flush=True)
            await asyncio.sleep(3)


def status(engine):
    t = engine.sched.now
    # Never value an open leg from a stale book/mark. Keep any flagged positions visible.
    open_marks = {}
    for symbol, ep in engine.episodes.items():
        fresh = engine.broker.ready(symbol, t)
        open_marks[symbol] = engine.unrealized(ep) if fresh else None
    return {
        "open_marks": open_marks,
        "feed_connected": any(engine.md.trades_ok.values()),
        "updated_ms": t,
        "utc": datetime.fromtimestamp(t / 1000, UTC).isoformat(timespec="seconds"),
        "venue": engine.maker_venue,
        "order_usd": engine.cfg.order_usd,
        "gap_pct": engine.cfg.gap_pct,
        "symbols": len(engine.markets),
        "depth_samples": sum(engine.samples.values()),
        "depth_covered": sum(engine.covered.values()),
        "ready": sum(
            engine.tradable(m) is None
            and engine.md.ref_price(i, t, engine.cfg.max_ref_age_sec * 1000) is not None
            for m, i in engine.markets.items()
        ),
        "orders": len(engine.broker.orders),
        "open": len(engine.episodes),
        "closed": engine.totals.episodes,
        "excluded": engine.totals.excluded_unknown,
        "paper_net": round(engine.totals.pnl, 4),
        "session": {**engine.counters.c, **engine.broker.counters.c},
    }


def resume(engine, store):
    version = VERSIONS[engine.maker_venue]
    data = store.load()
    config = json.loads(json.dumps(asdict(engine.cfg)))
    if data and (data.get("version") != version or data.get("config") != config):
        raise ValueError("different strategy or config, use a new --dir")
    if data.get("paper_account") and engine.account is None:
        raise ValueError(
            "paper account belongs to the continuous bot, use a different --dir for experiments"
        )
    if not data and any(p.exists() for p in (store.episodes_path, store.fills_path, store.gaps_path)):
        raise ValueError("existing logs without matching state, use a new --dir")
    if set(data.get("episodes", {})) - engine.markets.keys():
        raise ValueError("open market missing from live metadata")
    engine.samples.update(data.get("depth_samples", {}))
    engine.covered.update(data.get("depth_covered", {}))
    engine.coverage.update(data.get("entry_samples", {}))
    previous = Counter(data.get("cumulative", {}))
    first_started = data.get("first_started_ms", engine.sched.now)

    def save():
        snapshot = status(engine)
        store.save(
            dict(
                engine.snapshot(),
                version=version,
                first_started_ms=first_started,
                depth_samples=dict(engine.samples),
                depth_covered=dict(engine.covered),
                config=config,
                status=snapshot,
                cumulative=previous + Counter(snapshot["session"]),
                entry_samples=dict(engine.coverage),
            )
        )

    engine.on_change = save
    engine.on_episode = store.append_episode
    engine.on_fill_log = store.append_fill
    engine.on_gap = store.append_gap
    engine.written_ids = store.episode_ids()
    engine.history.extend(read_episodes(store))
    engine.restore(data)
    engine.start(engine.sched.now)
    return save


def scenarios(cfg, root, compare):
    if not compare:
        return [(cfg, root)]
    return [(replace(cfg, order_usd=cap), root / str(cap)) for cap in SIZES]


async def run(cfg, root, seconds, venue="aster", compare=False, check=False, *, cases=None, monitor=None):
    if cases is None:
        cases = scenarios(cfg, root, compare)
    stores = [] if check else [StateStore(folder / "state.json") for _, folder in cases]
    if len({s.path.exists() for s in stores}) > 1:
        raise ValueError("incomplete comparison, use a fresh --dir for both sizes")
    for store in stores:
        store.lock()
    metadata, engine_type = (
        (hyperliquid.discover, hyperliquid.HyperliquidEngine)
        if venue == "hyperliquid"
        else (discover, AsterEngine)
    )
    rules = await asyncio.to_thread(metadata, cfg.markets)
    print(
        f"{venue} paper / Binance",
        len(rules),
        "対象外",
        sorted(set(cfg.markets) - rules.keys()),
        flush=True,
    )
    t = now_ms()
    engines = [
        engine_type(
            config,
            rules,
            t,
            log=lambda msg, c=config: print(venue, c.order_usd, f"{c.gap_pct:.2%}", msg, flush=True),
        )
        for config, _ in cases
    ]
    if monitor is not None:
        monitor.prepare(engines)
    savers = [resume(engine, store) for engine, store in zip(engines, stores)]
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, done.set)
    if seconds:
        loop.call_later(seconds, done.set)
    task = asyncio.create_task(feeds(engines))
    timer = loop.time() + 15
    next_check = loop.time()
    try:
        while not done.is_set():
            if task.done():
                task.result()
                raise RuntimeError("feeds terminated")
            t = now_ms()
            for engine in engines:
                engine.advance(t)
            if monitor is not None and loop.time() >= next_check:
                monitor(engines)
                next_check = loop.time() + 5
            if loop.time() >= timer:
                for engine in engines:
                    print(json.dumps(status(engine)), flush=True)
                for save in savers:
                    save()
                timer = loop.time() + 60
            await asyncio.sleep(0.1)
        for engine in engines:
            print(json.dumps(status(engine)), flush=True)
            if check:
                required = [
                    venue + "_depthUpdate",
                    "binance_depthUpdate",
                    venue + "_markPriceUpdate",
                    "binance_markPriceUpdate",
                    "binance_aggTrade",
                ]
                if any(not engine.counters.get(k) for k in required) or not engine.broker.counters.get(
                    "orders_placed"
                ):
                    raise SystemExit("公開配信または模擬指値を確認できませんでした")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for save in savers:
            save()


def report(store):
    state = store.load()
    if state.get("version") not in VERSIONS.values():
        raise SystemExit("ペーパーの状態がありません")
    maker = next(v for v, code in VERSIONS.items() if code == state["version"])
    print(json.dumps(state["status"], ensure_ascii=False))
    cumulative = state.get("cumulative", {})
    samples = state.get("entry_samples", {})
    hours = sum(samples.values()) * state["config"]["grid_sec"] / 3600
    print(
        f"累計 仮想指値 {cumulative.get('orders_placed', 0)} 回 / 入口の指値あり {len(samples)} 銘柄、延べ約 {hours:.2f} 銘柄・時間"
    )
    records = {r["id"]: r for r in read_episodes(store) + state["outbox"]}
    valid = [r for r in records.values() if not r["pnl_excluded"]]
    reasons = Counter(f for r in records.values() if r["pnl_excluded"] for f in r["flags"])
    print(f"累計 決済 {len(records)} 件 / 集計対象 {len(valid)} 件 / 除外理由 {dict(reasons)}")
    for m in sorted({r["market"] for r in records.values()}):
        rows = [r for r in valid if r["market"] == m]
        print(
            m,
            f"対象 {len(rows)} 件 / うち利益 {sum(r['pnl'] > 0 for r in rows)} 件 / 純損益 {sum(r['pnl'] for r in rows):+.4f} USDT",
        )
    print(
        f"手数料 {sum(r['fees'] for r in valid):.4f} / 推定資金調達 {sum(r['funding_pdx'] + r['funding_bn'] for r in valid):+.4f} / 純損益 {sum(r['pnl'] for r in valid):+.4f} USDT"
    )
    for m, ep in state["episodes"].items():
        print(
            m,
            f"未決済 {maker} {ep['pdx_pos']:g} / Binance {ep['bn_pos']:g} / 入口 {ep['entry_usd']:.2f} USDT",
            ep["flags"],
        )


def summary(root, venue):
    print(f"{venue} / Binance  指値上限別の比較  金額はUSD換算")
    print("上限   両側の板が上限以上   仮想指値   未決済   決済   除外   集計対象の純損益")
    states = []
    for cap in SIZES:
        state = StateStore(root / str(cap) / "state.json").load()
        if state.get("version") != VERSIONS[venue] or state["config"]["order_usd"] != cap:
            raise SystemExit(f"対応する {cap} ドル版の記録がありません")
        states.append(state)
        if len(states) > 1 and states[0]["config"] | {"order_usd": cap} != state["config"]:
            raise SystemExit("注文上限以外の設定が異なります")
        total = state["totals"]
        n = sum(state["depth_samples"].values())
        ok = sum(state["depth_covered"].values())
        depth = f"{ok}/{n} ({ok / n:.1%})" if n else "未観測"
        net = f"{total['pnl']:+.4f}" if total["episodes"] > total["excluded_unknown"] else "未確定"
        print(
            f"{cap:>5}   {depth:>18}  {state['cumulative'].get('orders_placed', 0):>7}   {len(state['episodes']):>6}   {total['episodes']:>4}   {total['excluded_unknown']:>4}   {net}"
        )
    if states[0]["depth_samples"] != states[1]["depth_samples"]:
        print("両サイズで保存時点または観測範囲に差があります")
    print("最終保存", *[state["status"]["utc"] for state in states])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=["run", "check", "report", "compare", "summary"])
    ap.add_argument("--venue", choices=tuple(VERSIONS), default="aster")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--dir", type=Path)
    ap.add_argument("--seconds", type=int, help="check defaults to 30, run/compare continue until stopped")
    args = ap.parse_args()
    if args.seconds is not None and args.seconds <= 0:
        ap.error("--seconds must be positive")
    name = "astergap" if args.venue == "aster" else "hlgap"
    compare = args.command in ("compare", "summary")
    root = args.dir or Path("data") / (name + ("-compare" if compare else ""))
    if args.command == "summary":
        summary(root, args.venue)
    elif args.command == "report":
        report(StateStore(root / "state.json"))
    else:
        check = args.command == "check"
        cfg = load_config(args.config or Path(f"gap-{args.venue}.toml"), args.venue)
        asyncio.run(run(cfg, root, args.seconds or (30 if check else None), args.venue, compare, check))


if __name__ == "__main__":
    main()
