"""
置きっぱなしの指値 (はしご) のペーパー運用 (監視だけ。tx は送らない。秘密鍵も不要)
  python -m tbf.wickladder check                     設定のプールがチェーン上で読めるか確認
  python -m tbf.wickladder backfill --blocks 50000   直近のブロックをさかのぼって仮想売買し、集計を出して止まる
  python -m tbf.wickladder run                       監視を開始 (Ctrl-C で停止)。結果は CSV に足していく
  python -m tbf.wickladder report --hours 24         run の CSV を集計
  python -m tbf.wickladder config                    設定ファイルが読めるかだけ確かめる (通信しない。サーバーの更新前のチェック用)
共通オプション: --config wickladder.toml --csv <path> --pair <名前> --set offset_pct=0.02 (何個でも)
run のオプション: --metrics-port <番号> で 127.0.0.1:<番号>/metrics に Grafana 用の数字を出す
環境変数: ARB_RPC_<CHAIN> (RPC URL の上書き)、WICKLADDER_CONFIG / WICKLADDER_CSV / WICKLADDER_METRICS_PORT

run は設定ファイルが書き換わると (または SIGHUP で) 読み直す。組・置き方・幅は止めずに変えられる。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path

from tbf.http import UrllibHttp
from tbf.onchain.rpc import Rpc
from tbf.promtext import serve
from tbf.wickladder import chain, metrics
from tbf.wickladder.chain import PoolInfo, RetryHttp, SwapEvent
from tbf.wickladder.config import LadderConfig, PairConfig, load_config
from tbf.wickladder.metrics import Stats
from tbf.wickladder.report import (
    append_csv,
    append_placements,
    build_report,
    format_fill,
    placements_path,
    read_csv,
    read_placements,
)
from tbf.wickladder.sim import Fill, LadderSim, Params


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class _Ladder:
    """置き方 1 つぶん (仮想売買の状態機械と、記録済みの置き直しの回数)"""

    def __init__(self, name: str, params: Params, fee: float, sink: list[Fill]) -> None:
        self.name, self.params = name, params
        self.sim = LadderSim(params, name, fee, sink.append)
        self.placed = 0


class PairRunner:
    """組 1 つぶん。スワップは 1 回だけ読み、置き方ごとの仮想売買に配る"""

    def __init__(
        self, cfg: PairConfig, rpc: Rpc, thin: PoolInfo, ref: PoolInfo, csv_path: str, max_range: int, stats: Stats | None = None
    ) -> None:
        self.rpc, self.csv_path, self.max_range, self.stats = rpc, csv_path, max_range, stats
        self.thin, self.ref = thin, ref
        self.fills: list[Fill] = []
        self.ladders: dict[str, _Ladder] = {}
        self.cursor = 0  # ここまで読んだ
        self.swaps = 0
        self.errors = 0
        self.last_ok: float | None = None  # 最後にチェーンを読み終えた時刻
        # 最後に見た値段 (置き方を足したとき、すぐ置けるように渡す)
        self.last_ref: tuple[float, float] | None = None
        self.last_thin: tuple[float, float] | None = None
        self.cfg = cfg
        self.apply(cfg)

    def apply(self, cfg: PairConfig) -> list[str]:
        """置き方の一覧を cfg に合わせる。変わった・消えた置き方は畳む。戻り値は変更の説明"""
        self.cfg = cfg
        want = dict(cfg.sims())
        notes, changed = [], set()
        for name in list(self.ladders):
            if want.get(name) != self.ladders[name].params:
                self._drop(name)
                if name in want:
                    changed.add(name)
                    notes.append(f"{name} のパラメータを変えた (持っていた約定は今の値段で外した)")
                else:
                    notes.append(f"{name} を畳んだ")
        for name, prm in want.items():
            if name not in self.ladders:
                lad = _Ladder(name, prm, self.thin.fee / 1e6, self.fills)
                if self.last_ref is not None:
                    lad.sim.on_ref(self.last_ref[0] - prm.react_delay_sec, self.last_ref[1])
                if self.last_thin is not None:
                    lad.sim.on_thin(*self.last_thin)
                self.ladders[name] = lad
                if name not in changed:
                    notes.append(f"{name} を足した")
        self._flush()
        return notes

    def close(self) -> None:
        for name in list(self.ladders):
            self._drop(name)
        self._flush()

    def _drop(self, name: str) -> None:
        lad = self.ladders.pop(name)
        lad.sim.close()
        self._record_placements(lad, time.time())

    async def seed(self, head: int) -> None:
        """今の値段を読んで、最初のスワップを待たずに注文を置けるようにする"""
        ref_price, thin_price = await chain.slot0_prices(self.rpc, [self.ref, self.thin])
        ts = await chain.block_ts(self.rpc, head)
        self.last_ref, self.last_thin = (ts, ref_price), (ts, thin_price)
        for lad in self.ladders.values():
            # 起動の前から見えていた値段として入れる
            lad.sim.on_ref(ts - lad.params.react_delay_sec, self.last_ref[1])
            lad.sim.on_thin(*self.last_thin)

    async def catch_up(self, head: int) -> None:
        while self.cursor < head:
            to = min(head, self.cursor + self.max_range)
            refs = await chain.fetch_swaps(self.rpc, self.ref, self.cursor + 1, to)
            thins = await chain.fetch_swaps(self.rpc, self.thin, self.cursor + 1, to)
            self.swaps += len(thins)
            merged: list[tuple[SwapEvent, bool]] = [(e, True) for e in refs] + [(e, False) for e in thins]
            for ev, is_ref in sorted(merged, key=lambda x: (x[0].block, x[0].log_index)):
                if is_ref:
                    self.last_ref = (ev.ts, self.ref.price(ev.sqrt_price))
                    for lad in self.ladders.values():
                        lad.sim.on_ref(*self.last_ref)
                else:
                    price = self.thin.price(ev.sqrt_price)
                    self.last_thin = (ev.ts, price)
                    for lad in self.ladders.values():
                        lad.sim.on_thin(ev.ts, price, ev.block, ev.tx, ev.quote_amount)
            self.cursor = to
            self._flush()
        ts = await chain.block_ts(self.rpc, head)
        for lad in self.ladders.values():
            lad.sim.on_time(ts)
            self._record_placements(lad, ts)
        self._flush()

    def _record_placements(self, lad: _Ladder, ts: float) -> None:
        if lad.sim.placements > lad.placed:
            append_placements(self.csv_path, lad.name, ts, lad.sim.placements - lad.placed)
            if self.stats is not None:
                self.stats.add_placements(lad.name, lad.sim.placements - lad.placed)
            lad.placed = lad.sim.placements

    def _flush(self) -> None:
        for r in self.fills:
            append_csv(self.csv_path, r)
            if self.stats is not None:
                self.stats.add_fill(r)
            _log(format_fill(r, self.thin.quote_symbol))
        self.fills.clear()


async def _make_runner(p: PairConfig, rpc: Rpc, csv_path: str, max_range: int, stats: Stats | None = None) -> PairRunner:
    thin = await chain.load_pool(rpc, p.name, p.thin, p.quote)
    ref = await chain.load_pool(rpc, p.name + " (基準)", p.ref, p.ref_quote)
    if thin.alt_symbol != ref.alt_symbol:
        raise ValueError(f"{p.name}: 置く先 ({thin.alt_symbol}) と基準 ({ref.alt_symbol}) でトークンが違う")
    variants = ", ".join(f"{n.split('/')[-1]} (距離 {v.offset_pct:.1%} 置き直し {v.recenter_pct:.1%} 額 {v.order_amount:g})" for n, v in p.sims())
    _log(
        f"{p.name}: {thin.alt_symbol}/{thin.quote_symbol} 手数料 {thin.fee / 1e4:.2f}% に置く。"
        f"基準は {ref.alt_symbol}/{ref.quote_symbol} 手数料 {ref.fee / 1e4:.2f}% ({p.chain})。置き方: {variants}"
    )
    return PairRunner(p, rpc, thin, ref, csv_path, max_range, stats)


class Fleet:
    """動いている組の全体。設定の読み直しで、組を足す・外す・置き方を変える"""

    def __init__(self, csv_path: str, stats: Stats | None = None) -> None:
        self.csv_path, self.stats = csv_path, stats
        self.http = RetryHttp(UrllibHttp(timeout=15))
        self.rpcs: dict[str, Rpc] = {}
        self.urls: dict[str, str] = {}
        self.runners: dict[str, PairRunner] = {}
        self.cfg: LadderConfig | None = None

    def _rpc(self, cfg: LadderConfig, chain: str) -> Rpc:
        if self.urls.get(chain) != cfg.rpc[chain]:
            self.rpcs[chain], self.urls[chain] = Rpc(self.http, cfg.rpc[chain]), cfg.rpc[chain]
        return self.rpcs[chain]

    async def apply(self, cfg: LadderConfig, live: bool) -> None:
        """cfg に合わせる。live なら新しい組は今のブロックから読み始める"""
        want = {p.name: p for p in cfg.pairs}
        for name in list(self.runners):
            r = self.runners[name]
            p = want.get(name)
            if p is None or p.pools_key != r.cfg.pools_key or cfg.rpc[p.chain] != self.urls.get(p.chain):
                r.close()
                del self.runners[name]
                _log(f"{name}: 外した" if p is None else f"{name}: プールか RPC が変わったので読み直す")
        for name, p in want.items():
            if name in self.runners:
                for note in self.runners[name].apply(p):
                    _log(f"{name}: {note}")
                continue
            r = await _make_runner(p, self._rpc(cfg, p.chain), self.csv_path, cfg.max_block_range, self.stats)
            if live:
                r.cursor = await head(r)
                await r.seed(r.cursor)
            self.runners[name] = r
        self.cfg = cfg

    def gas(self) -> dict[str, float]:
        return {n: prm.gas_per_tx for r in self.runners.values() for n, prm in r.cfg.sims()}

    def close(self) -> None:
        for r in self.runners.values():
            r.close()


async def head(r: PairRunner) -> int:
    return await chain.head(r.rpc)


def _gas_from_config(cfg: LadderConfig) -> dict[str, float]:
    return {n: prm.gas_per_tx for p in cfg.pairs for n, prm in p.sims()}


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tbf.wickladder")
    ap.add_argument("command", choices=["check", "run", "backfill", "report", "config"])
    ap.add_argument("--config", default=os.environ.get("WICKLADDER_CONFIG", "wickladder.toml"))
    ap.add_argument("--csv", default=None, help="結果の CSV (既定: run は data/wickladder.csv、backfill は data/wickladder_backfill.csv)")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--blocks", type=int, default=50_000, help="backfill でさかのぼるブロック数 (組ごと)")
    ap.add_argument("--pair", action="append", default=[], help="この組だけ (名前。何個でも)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="パラメータの上書き")
    ap.add_argument(
        "--metrics-port", type=int, default=int(os.environ.get("WICKLADDER_METRICS_PORT") or 0),
        help="run のとき、この番号で 127.0.0.1:<port>/metrics を出す (Grafana 用。0 なら出さない)",
    )
    a = ap.parse_args(argv)

    overrides = dict(s.split("=", 1) for s in a.set)

    def load() -> LadderConfig:
        cfg = load_config(a.config, overrides)
        if a.pair:
            unknown = set(a.pair) - {p.name for p in cfg.pairs}
            if unknown:
                raise ValueError(f"unknown pair: {', '.join(sorted(unknown))}")
            cfg = replace(cfg, pairs=[p for p in cfg.pairs if p.name in a.pair])
        return cfg

    csv_path = a.csv or os.environ.get("WICKLADDER_CSV") or (
        "data/wickladder_backfill.csv" if a.command == "backfill" else "data/wickladder.csv"
    )
    try:
        cfg = load()
    except Exception as e:  # noqa: BLE001
        if a.command != "report":
            ap.error(f"{a.config}: {e}")
        # 集計は設定が無くても出す (ガス代の見積もりだけ省く)
        print(f"設定が読めないので、ガス代の見積もりを省く: {e}", file=sys.stderr)
        cfg = None
    if a.command == "config":
        print(f"{a.config}: OK ({', '.join(p.name for p in cfg.pairs)})")
        return 0
    if a.command == "report":
        since = time.time() - a.hours * 3600
        gas = _gas_from_config(cfg) if cfg else {}
        print(build_report(read_csv(csv_path, since), read_placements(csv_path, since), gas))
        return 0

    # run では、損益などの累計を CSV から読み直して続きから数える (Grafana 用)
    fleet = Fleet(csv_path, Stats.load(csv_path) if a.command == "run" else None)
    try:
        await fleet.apply(cfg, live=False)
    except Exception as e:  # noqa: BLE001
        _log(f"check failed: {type(e).__name__}: {e}")
        return 1
    if a.command == "check":
        _log("config OK")
        return 0

    stop, reload = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    if a.command == "backfill":
        # 毎回まっさらにする (同じ区間を何度も読み直してパラメータを比べるため)
        Path(csv_path).unlink(missing_ok=True)
        placements_path(csv_path).unlink(missing_ok=True)
        for name, r in fleet.runners.items():
            h = await head(r)
            r.cursor = max(0, h - a.blocks)
            _log(f"{name}: ブロック {r.cursor + 1}..{h} を読む")
            await r.catch_up(h)
            _log(f"{name}: 薄いプールのスワップ {r.swaps} 件、置き直し " + ", ".join(f"{n} {lad.sim.placements} 回" for n, lad in r.ladders.items()))
        fleet.close()
        print(build_report(read_csv(csv_path), read_placements(csv_path), fleet.gas()))
        return 0

    loop.add_signal_handler(signal.SIGHUP, reload.set)
    for r in fleet.runners.values():
        r.cursor = await head(r)
        await r.seed(r.cursor)
    mtime = Path(a.config).stat().st_mtime
    server = None
    if a.metrics_port:
        server = await serve(a.metrics_port, lambda: metrics.render(fleet, fleet.stats))
        _log(f"数字を http://127.0.0.1:{a.metrics_port}/metrics に出す")
    _log(f"paper run started: {', '.join(fleet.runners)} every {cfg.poll_interval_sec}s -> {csv_path} (設定 {a.config} は書き換えると読み直す)")
    while not stop.is_set():
        try:
            now_mtime = Path(a.config).stat().st_mtime
        except OSError:
            now_mtime = mtime
        if reload.is_set() or now_mtime != mtime:
            reload.clear()
            mtime = now_mtime
            try:
                await fleet.apply(load(), live=True)
                _log(f"設定を読み直した: {', '.join(fleet.runners)}")
            except Exception as e:  # noqa: BLE001
                fleet.stats.reload_errors += 1
                _log(f"設定を読み直せなかったので、前の設定のまま続ける: {type(e).__name__}: {e}")
        for name, r in list(fleet.runners.items()):
            try:
                await r.catch_up(await head(r))
                r.last_ok = time.time()
            except Exception as e:  # noqa: BLE001
                r.errors += 1
                _log(f"{name}: {type(e).__name__}: {e}")
        try:
            await asyncio.wait_for(stop.wait(), timeout=fleet.cfg.poll_interval_sec)
        except asyncio.TimeoutError:
            pass
    # 持っている約定を今の値段で外して記録してから止まる
    fleet.close()
    if server is not None:
        server.close()
    _log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
