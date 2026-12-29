"""
ETH・BTC 系ラップトークンの割安の見張り (paper だけ。発注の機能は無い)。

    python3 -m tbf.lstdip config               # 設定が読めるかだけ見る (通信しない)
    python3 -m tbf.lstdip once                 # 全チェーンを 1 回読んで、いまの割引を表示
    python3 -m tbf.lstdip run                  # 見張り続ける
    python3 -m tbf.lstdip report               # 集計 (run の最中でもよい)
    (run / once / report / config に --chain arbitrum などを付けると、そのチェーンだけ。記録も別のファイルになる)
    python3 -m tbf.lstdip replay --chain ethereum --start "2026-04-19 16:15" --minutes 15   # 過去の時間帯を同じコードで再生

環境変数: LSTDIP_CONFIG (既定 lstdip.toml), LSTDIP_DB (既定 data/lstdip.sqlite、--chain を付けたら data/lstdip-<チェーン>.sqlite), WEBHOOK_URL (無ければ通知なし),
LSTDIP_METRICS_PORT (Grafana 用の数字の番号。無ければ出さない),
LSTDIP_ADOPT (チェーンごとに分ける前の記録。--chain で初めて動かすときに、自分のチェーンの分だけ写す),
LSTDIP_RPC_<チェーン名の大文字> (RPC の差し替え。カンマ区切り)。
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import fcntl
import os
import signal
import threading
import time
import tomllib
from collections import deque
from pathlib import Path

from tbf.http import UrllibHttp
from tbf.lstdip.chain import KINDS, Chain, Route, RpcError
from tbf.lstdip.report import metrics, report
from tbf.lstdip.store import Store, adopt
from tbf.lstdip.watcher import SPOT, Watcher
from tbf.lstdip.engine import discount
from tbf.promtext import serve
from tbf.worker.notify import Notifier


BACKFILL_SEC = 3600
FAILED: dict[str, deque[float]] = {}  # チェーンごとの、読み取りに失敗した時刻 (/metrics 用)
LAST_OK: dict[str, float] = {}  # チェーンごとの、最後に読めた時刻 (/metrics 用)


def load(path: str, only: str | None = None) -> dict:
    """only を渡すと、そのチェーンだけを見張る (cfg["watch"])。ethereum の接続先は、ドル価格と交換比率を読むのでいつも使う"""
    cfg = tomllib.loads(Path(path).read_text())
    if not 5 <= cfg["poll_interval_sec"] <= 60:
        raise SystemExit("poll_interval_sec は 5〜60 秒")
    for c in cfg["chains"]:  # チェーンに書いてあればそれを、無ければ全体の sizes_usd を使う
        c.setdefault("sizes_usd", cfg.get("sizes_usd"))
        if not c["sizes_usd"] or any(s <= 0 for s in c["sizes_usd"]):
            raise SystemExit(f"{c['name']}: sizes_usd は正の金額を 1 つ以上")
    names = {c["name"] for c in cfg["chains"]}
    if only and only not in names:
        raise SystemExit(f"{only} は設定に無い (あるのは {', '.join(sorted(names))})")
    cfg["watch"] = [c["name"] for c in cfg["chains"] if only in (None, c["name"])]
    cfg["bot"] = f"lstdip-{only}" if only else "lstdip"
    cfg["sizes_usd"] = sorted({s for c in cfg["chains"] if c["name"] in cfg["watch"] for s in c["sizes_usd"]})
    if "ethereum" not in names:
        raise SystemExit("ドル価格を読むため ethereum は必ず要る")
    routes = [Route(**p) for p in cfg["pools"]]
    for r in routes:
        if r.chain not in names or r.kind not in KINDS or r.unit not in SPOT or r.asset_i not in (0, 1):
            raise SystemExit(f"pools の書き方がおかしい: {r}")
    if len({r.key for r in routes}) != len(routes):
        raise SystemExit("pools に重複がある")
    cfg["routes"] = [r for r in routes if r.chain in cfg["watch"]]
    return cfg


def chain_of(c: dict) -> Chain:
    env = os.environ.get("LSTDIP_RPC_" + c["name"].upper())
    return Chain(c["name"], env.split(",") if env else c["rpcs"], c["archive_rpcs"], batch=c["batch"])


def watcher_of(cfg: dict, name: str, store: Store, say) -> Watcher:
    c = {x["name"]: x for x in cfg["chains"]}
    return Watcher(chain_of(c[name]), chain_of(c["ethereum"]), [r for r in cfg["routes"] if r.chain == name], store, c[name]["sizes_usd"], c[name]["gas_units"], c[name]["tip_gwei"], say=say)


def log(msg: str) -> None:
    print(time.strftime("%F %T", time.gmtime()), msg, flush=True)


def loop(cfg: dict, name: str, db: str, stop: threading.Event) -> None:
    notifier = Notifier(UrllibHttp(timeout=10), os.environ.get("WEBHOOK_URL"), cfg["bot"])

    def say(msg: str) -> None:
        log(msg)
        if msg.startswith("[paper]"):
            asyncio.run(notifier.send(msg))

    store = Store(db)
    w = watcher_of(cfg, name, store, say)
    fill_at, first, fails = 0.0, True, 0
    while not stop.is_set():
        t0 = time.time()
        try:
            if t0 >= fill_at:  # 起動時と、その後は 1 時間ごと (読めなかった日や、止まっていた日を埋める)
                try:
                    n, done = w.backfill(budget_sec=60)
                except RpcError as err:  # 過去の値段が読めなくても、今の値段の見張りは続ける
                    log(f"{name}: 過去の値段が読めない ({err})")
                    n, done = 0, False
                if n or first:
                    log(f"{name}: 過去の値段を {n} 回ぶん読んだ{'' if done else ' (途中。続きは 2 分後)'}。{len(w.routes)} 通りを見張る")
                fill_at, first = t0 + (BACKFILL_SEC if done else 120), False
            w.tick()
            store.poll(name, t0)
            LAST_OK[name] = t0
            if not w.usd_fresh():  # ドル価格が古いまま。見張りは続くが、口座は止まっている
                FAILED.setdefault(name, deque(maxlen=1000)).append(t0)
            fails = 0
        except RpcError as err:
            fails += 1
            FAILED.setdefault(name, deque(maxlen=1000)).append(t0)
            store.poll(name, t0, str(err)[:200])
            if fails in (1, 10, 100):
                log(f"{name}: 読み取り失敗 {fails} 回連続 {err}")
        # 失敗が続くときは間をあける (最大 2 分)
        stop.wait(max(1.0, min(120, cfg["poll_interval_sec"] * (1 + min(fails, 10))) - (time.time() - t0)))


def serve_metrics(db: str, port: int, sizes: list[int]) -> None:
    def errors() -> dict[str, int]:
        since = time.time() - 3600
        return {name: sum(t > since for t in list(ts)) for name, ts in list(FAILED.items())}

    async def main() -> None:
        store = Store(db)
        async with await serve(port, lambda: metrics(store, LAST_OK, sizes, errors())) as s:
            await s.serve_forever()

    asyncio.run(main())


def run(cfg: dict, db: str) -> None:
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    lock = open(db + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f"{db} は別のプロセスが使っている")
    old = os.environ.get("LSTDIP_ADOPT")
    if old and len(cfg["watch"]) == 1 and adopt(old, db, cfg["watch"][0]):
        log(f"{cfg['bot']}: 分ける前の記録 {old} から、自分のチェーンの分を写した")
    stop, crashed = threading.Event(), []
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    def guarded(name: str) -> None:
        try:
            loop(cfg, name, db, stop)
        except Exception as err:  # noqa: BLE001  1 本だけ黙って止まるのを避け、全体を落として再起動に任せる
            crashed.append(f"{name}: {err!r}")
            stop.set()

    Store(db)
    threads = [threading.Thread(target=guarded, args=(name,)) for name in cfg["watch"]]
    LAST_OK.update({name: time.time() for name in cfg["watch"]})  # 起動直後から、読めない時間を数え始める
    port = int(os.environ.get("LSTDIP_METRICS_PORT") or 0)
    if port:
        threading.Thread(target=serve_metrics, args=(db, port, cfg["sizes_usd"]), daemon=True).start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if crashed:
        raise SystemExit("; ".join(crashed))


def once(cfg: dict) -> None:
    for name in cfg["watch"]:
        w = watcher_of(cfg, name, Store(":memory:"), log)
        w.backfill(per_day=1)
        snap = w.chain.read(w._spot_quotes())
        print(f"== {name}  ガスの基本料 {w.chain.base_fee():.3f} gwei")
        for r, got in zip(w.routes, snap.out):
            ref = w.ref(r, snap.ts)
            d = discount(SPOT[r.unit], got, ref) if got and ref else None
            print(f"  {r.asset + '/' + r.quote:16} {r.pool[:10]} {r.kind:6} 割引 " + (f"{d:+.3%}" if d is not None else "不明"))


def replay(cfg: dict, name: str, start: str, minutes: float) -> None:
    store = Store(":memory:")
    w = watcher_of(cfg, name, store, lambda m: print("   ", m))
    ch = w.chain
    block = ch.block_at(calendar.timegm(time.strptime(start, "%Y-%m-%d %H:%M")), 15)
    sec = (ch.read([], block).ts - ch.read([], block - 2000).ts) / 2000
    print(f"{name} ブロック {block} から {minutes} 分。基準用に {w.backfill(block)[0]} 回読んだ")
    w.usd = {}
    step = max(1, round(cfg["poll_interval_sec"] / sec))
    for b in range(block, block + int(minutes * 60 / sec), step):
        try:
            w.tick(b)
        except RpcError as err:
            print("   ", b, err)
    print(report(store, cfg["sizes_usd"]))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["config", "once", "run", "report", "replay"])
    ap.add_argument("--chain", help="このチェーンだけ (replay は無ければ ethereum)")
    ap.add_argument("--start", help="UTC。例: 2026-04-19 16:15")
    ap.add_argument("--minutes", type=float, default=15)
    a = ap.parse_args()
    only = a.chain or ("ethereum" if a.cmd == "replay" else None)
    cfg = load(os.environ.get("LSTDIP_CONFIG", "lstdip.toml"), only)
    db = os.environ.get("LSTDIP_DB", f"data/{cfg['bot']}.sqlite")
    if a.cmd == "config":
        print(f"設定は読めた: {', '.join(cfg['watch'])} の {len(cfg['routes'])} 通り")
    elif a.cmd == "run":
        run(cfg, db)
    elif a.cmd == "report":
        if not Path(db).exists():  # 空のファイルを作ると、分ける前の記録を写さなくなる
            raise SystemExit(f"{db} がまだ無い")
        print(report(Store(db), cfg["sizes_usd"]))
    elif a.cmd == "once":
        once(cfg)
    elif not a.start:
        ap.error("replay には --start が要る")
    else:
        replay(cfg, only, a.start, a.minutes)


if __name__ == "__main__":
    main()
