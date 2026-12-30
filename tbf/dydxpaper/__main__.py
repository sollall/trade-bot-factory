"""dYdX BTC 超短期ペーパー。取引所への発注機能はありません。"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import math
import signal
import time
import tomllib
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from tbf.dydxpaper.engine import Config, Engine

LOG = Path("data/dydxpaper/events.jsonl")


def summary(records):
    counts = Counter()
    kinds = Counter()
    pnl = Counter()
    fees = 0.0
    active = set()
    last = None
    for r in records:
        event = r["event"]
        counts[event] += 1
        if event in ("heartbeat", "finish"):
            last = r
        if event == "fill":
            active.add(r["run"])
        if event in ("close", "unpriced"):
            active.discard(r["run"])
        if event == "close":
            label = "清算" if r["kind"] == "LIQUIDATED" else "その他"
            kinds[label] += 1
            pnl[label] += r["net"]
            fees += r["fees"]
    lines = [
        f"BTC-USD paper | 急変 {counts['shock']} / 指値 {counts['quote']} / 仮約定 {counts['fill']}"
        f" / ヘッジ {counts['hedge']} / 決済 {counts['close']}",
        f"清算売買の観測 {counts['liquidation']} / 予測水準に到達 {counts['oracle_hit']}"
        f" / 切断 {counts['disconnect']} / 未決済 {len(active)} / 評価不能 {counts['unpriced']}",
    ]
    if counts["close"]:
        lines.append(f"決済分の純損益 {sum(pnl.values()):+.4f} USD (手数料 {fees:.4f} USD 控除済み)")
        lines.extend(f"  {k} {kinds[k]}件 {pnl[k]:+.4f} USD" for k in ("清算", "その他"))
    else:
        lines.append("決済なし。損益は未評価です。")
    if active or counts["unpriced"]:
        lines.append("注意: 未決済・評価不能の損益を含みません。")
    if last:
        c = Counter(last["counts"])
        lines.append(f"直近の実行 | dYdX板 {c['book']} / 外部板 {c['ref']} / オラクル {c['oracle']}"
                     f" / 約定配信 {c['trade']} / 監視可能 {c['ready_ticks']} 回 / 最大乖離 {last['gap_bp']:.2f} bp")
    return "\n".join(lines)


def dump(fp, row):
    fp.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")


def lines(fp):
    for line in fp:
        if line.strip():
            yield json.loads(line)


def replay(path, override=None):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        it = lines(f)
        header = next(it, {})
        if header.get("format") != "dydxpaper-1":
            raise ValueError("dydxpaper の記録ではありません")
        output = []
        engine = Engine(Config(**(header["config"] | (override or {}))), output.append)
        for msg in it:
            engine.on(msg.pop("ts"), msg)
        engine.stop()
        output.append(engine.status("finish"))
        return [dict(r, run="replay") for r in output]


async def run(cfg, seconds, log, record):
    from tbf.dydxpaper.feeds import stream

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    start = time.time_ns()
    run_id = str(start)
    origin = time.monotonic_ns()

    def now():
        return (start + time.monotonic_ns() - origin) // 1_000_000

    with ExitStack() as stack:
        log.parent.mkdir(parents=True, exist_ok=True)
        f = stack.enter_context(log.open("a", encoding="utf-8", buffering=1))
        tape = None
        if record:
            record.parent.mkdir(parents=True, exist_ok=True)
            tape = stack.enter_context(gzip.open(record, "xt", encoding="utf-8"))
            dump(tape, dict(format="dydxpaper-1", config=asdict(cfg)))

        def write(row):
            dump(f, dict(row, run=run_id))
            if row["event"] not in ("liquidation", "start"):
                print(row, flush=True)

        engine = Engine(cfg, write)

        def emit(data):
            t = now()
            if tape:
                dump(tape, dict(data, ts=t))
            engine.on(t, data)

        async def pulse():
            next_report = now() + 30000
            while True:
                emit({"type": "tick"})
                if engine.halted:
                    task.cancel()
                    return
                if now() >= next_report:
                    write(engine.status("heartbeat"))
                    next_report = now() + 30000
                await asyncio.sleep(0.05)

        print(f"BTC-USD PAPER | {log} | run={run_id}", flush=True)
        write(dict(ts=now(), event="start", config=asdict(cfg)))
        try:
            if hasattr(loop, "add_signal_handler"):
                for sig in (signal.SIGTERM, signal.SIGINT):
                    try:
                        loop.add_signal_handler(sig, task.cancel)
                        stack.callback(loop.remove_signal_handler, sig)
                    except NotImplementedError:
                        pass
            async with asyncio.timeout(seconds or None):
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(pulse())
                    tasks.create_task(stream(emit))
        except (TimeoutError, asyncio.CancelledError):
            pass
        finally:
            engine.stop()
            write(engine.status("finish"))
        if engine.halted:
            print("ポジションの損益を確定できないため停止しました。")
            return 2
        if not engine.stats["ready_ticks"]:
            print("両市場とオラクルの有効データが揃いませんでした。")
            return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    live = sub.add_parser("run", help="公開配信で仮想売買。実注文不可")
    live.add_argument("--seconds", type=float, default=0, help="0なら停止するまで")
    live.add_argument("--record", type=Path, help="受信順を保存する新規ファイル (.jsonl.gz)")
    offline = sub.add_parser("replay", help="記録した受信順で再計算。既定は記録時の設定")
    offline.add_argument("record", type=Path)
    report = sub.add_parser("report", help="指定ログの全実行の集計")
    for p in (live, report):
        p.add_argument("--log", type=Path, default=LOG)
    for p in (live, offline):
        p.add_argument("--config", type=Path, help="既定値を上書きする TOML")
    a = parser.parse_args(argv)
    if a.cmd == "report":
        if not a.log.is_file():
            parser.error(f"ログがありません {a.log}")
        with a.log.open(encoding="utf-8") as f:
            print(summary(lines(f)))
        return 0
    try:
        params = tomllib.loads(a.config.read_text(encoding="utf-8")) if a.config else {}
        if a.cmd == "replay":
            print(summary(replay(a.record, params)))
            return 0
        cfg = Config(**params)
    except (ValueError, OSError, TypeError) as exc:
        parser.error(str(exc))
    if not math.isfinite(a.seconds) or a.seconds < 0:
        parser.error("seconds")
    if a.record and (a.record.exists() or a.record.resolve() == a.log.resolve()):
        parser.error("記録には未使用のパスを指定してください")
    return asyncio.run(run(cfg, a.seconds, a.log, a.record))


if __name__ == "__main__":
    raise SystemExit(main())
