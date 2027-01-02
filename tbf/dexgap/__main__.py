"""
取引所ごとに 1 つの価格差 bot (いまは paper だけ)。取引所に Hyperliquid から離した指値を置き、刺さったら Hyperliquid でヘッジして、
取引所の指値で閉じる。売買の決まりと記録は gap-paradex と同じコード (docs/dexgap.md)
  python -m tbf.dexgap reya check [--seconds 30]   公開 API と WebSocket が読めるか (状態は書かない)
  python -m tbf.dexgap reya run                    動かす (Ctrl-C / SIGTERM で止める)
  python -m tbf.dexgap reya report [--hours 24]    集計
  python -m tbf.dexgap reya config                 設定が読めるかだけ (通信しない)
取引所: reya / nado / edgex / extended / aster。設定は gap-<取引所>.toml、状態は data/gap-<取引所>/state.json
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tomllib
from dataclasses import replace
from functools import partial
from pathlib import Path

from tbf.dexgap.engine import DexEngine
from tbf.dexgap.fast import run_lead
from tbf.dexgap.feed import VenueConn
from tbf.dexgap.usual import UsualGap
from tbf.dexgap.venues import VENUES, ExtendedTrades, Listing, listings
from tbf.pdxgap import hyperliquid
from tbf.pdxgap.__main__ import cmd_check, cmd_run
from tbf.pdxgap.broker import check_mode, make_broker
from tbf.pdxgap.config import GRID, HYPERLIQUID, ON_HEDGE, ON_LEAD, Config, from_dict
from tbf.pdxgap.feeds import Rest
from tbf.pdxgap.market import MarketInfo, Scheduler
from tbf.pdxgap.report import build_report, compare_report
from tbf.pdxgap.state import StateStore


def load_config(path: str | Path) -> Config:
    raw = tomllib.loads(Path(path).read_text())
    fees = raw.pop("fees", {})
    if set(fees) != {"maker", "taker", "hl_taker"}:
        raise ValueError("[fees] は maker・taker・hl_taker の 3 つ")
    raw["fees"] = {"pdx_maker": fees["maker"], "pdx_taker": fees["taker"], "hl_taker": fees["hl_taker"]}
    cfg = from_dict({"hedge": HYPERLIQUID, "exclude": [], **raw})
    if cfg.hedge != HYPERLIQUID or cfg.after_max_hold != "keep":
        # 最良気配しか受けていないので、板を食って閉じる模擬はできない
        raise ValueError('hedge は "hyperliquid"、after_max_hold は "keep" だけ')
    return cfg


def core_name(base: str) -> tuple[str, int]:
    """kPEPE・1000PEPE → (PEPE, 1000)"""
    for prefix in ("1000", "k"):
        rest = base.removeprefix(prefix)
        if rest != base and rest[:1].isupper():
            return rest, 1000
    return base, 1


# 取引所の名前 → xyz の名前 (違うものだけ)。単位が合っているかは、起動時に値段の比で確かめる (Engine.check_ratios)
XYZ_NAMES = {
    "XAU": "GOLD", "XAG": "SILVER", "XPT": "PLATINUM", "XPD": "PALLADIUM", "XCU": "COPPER", "WTI": "CL", "BZ": "BRENTOIL", "XBR": "BRENTOIL",
    "NG": "NATGAS", "XNG": "NATGAS", "US500": "SP500", "SPX500m": "SP500", "US100": "XYZ100", "TECH100m": "XYZ100", "SKHYNIX": "SKHX",
    "SAMSUNG": "SMSN", "USDJPY": "JPY", "ANTHROP": "ANT", "ANTHROPIC": "ANT",
}


def map_universe(rows: list[Listing], universe: list[dict], only: tuple[str, ...] = (), xyz: list[dict] | None = None,
                 taker: float = 0.0) -> tuple[dict[str, str], list[MarketInfo], list[str]]:
    """戻り値: (取引所の識別子 → 銘柄名, 対応した銘柄, 対応が無い名前)。銘柄名は Hyperliquid の coin を使う。標準の perp を先に探す"""
    hl, other, names, infos, miss = hyperliquid.listed(universe), hyperliquid.listed(xyz or []), {}, [], []
    for x in rows:
        found, fee = hyperliquid.match(*core_name(x.base), hl), None
        if found is None:
            base = x.base.removesuffix("_24_5")    # Extended の株の名前
            row = other.get("xyz:" + XYZ_NAMES.get(base, base))
            if row is None or row["name"] in names.values():
                miss.append(x.base)
                continue
            found, fee = (row["name"], 1.0, 10.0 ** -int(row["szDecimals"])), hyperliquid.taker_fee(row, taker)
        coin, ratio, step = found
        if coin in names.values():
            raise ValueError(f"{coin} に対応する銘柄が 2 つある")
        names[x.key] = coin
        if not only or coin in only:
            infos.append(MarketInfo(coin, coin, ratio, x.tick, x.size_step, max(x.min_usd, x.min_qty * x.mark), step, band=x.band, hedge_fee=fee))
    return names, infos, miss


# 比較する置き直し方と、指値の置き直し・取り消しが効くまでの遅れ (ms)
VARIANTS = ((GRID, 300), (ON_HEDGE, 100), (ON_HEDGE, 300), (ON_HEDGE, 1000), (ON_LEAD, 100), (ON_LEAD, 300), (ON_LEAD, 1000))
LETTER = {GRID: "A", ON_HEDGE: "B", ON_LEAD: "C"}


def variant_name(cfg: Config) -> str:
    return f"{LETTER[cfg.requote]}-{cfg.paper.order_latency_ms}ms"


RAW = "-補正なし"      # ふだんのずれを足さない口座の名前に付ける


def variant_path(state_path: str, name: str) -> Path:
    return Path(state_path).parent / "variants" / name / "state.json"


class DexMaker:
    sample = ("BTC", "ETH")
    shadow = False       # Binance は読まない
    poll_marks = True

    def __init__(self, venue) -> None:
        self.venue, self.label = venue, venue.label
        self.engine = partial(DexEngine, venue)
        self.names: dict[str, str] = {}

    async def universe(self, rest: Rest, cfg: Config) -> tuple[list[MarketInfo], list[str]]:
        rows = await asyncio.to_thread(listings, self.venue.name)
        universe, _ = await hyperliquid.meta_and_ctxs(rest.http, rest.hl)
        xyz = None
        if cfg.hl_dexes:
            xyz, _ = await hyperliquid.meta_and_ctxs(rest.http, rest.hl, "xyz")
            self.sample = ("BTC", "ETH", "xyz:CL", "xyz:GOLD")
        self.names, infos, miss = map_universe(rows, universe, cfg.markets, xyz, cfg.fees.hl_taker)
        return infos, miss

    async def marks(self, rest: Rest) -> list[Listing]:
        return await asyncio.to_thread(listings, self.venue.name)

    def apply_marks(self, eng: DexEngine, rows: list[Listing], now: int) -> None:
        for x in rows:
            m = self.names.get(x.key)
            if m in eng.markets:
                eng.on_listing(m, x, now)

    def attach(self, eng: DexEngine, cfg: Config, state_path: str) -> None:
        """置き直し方の違う仮想口座を足す。受信データは eng と同じものを読む"""
        eng.variant = variant_name(cfg)
        if cfg.usual_hours:
            eng.usual = UsualGap(cfg.usual_hours, Path(state_path).parent / "usual.json")
            eng.usual.load(eng.sched.now)
        if not cfg.compare:
            return
        configs = [replace(cfg, requote=how, paper=replace(cfg.paper, order_latency_ms=ms)) for how, ms in VARIANTS]
        plans = [(variant_name(c), c) for c in configs if variant_name(c) != eng.variant]
        if cfg.usual_hours:
            plans.append((eng.variant + RAW, replace(cfg, usual_hours=0.0)))
        for name, c in plans:
            store, sched = StateStore(variant_path(state_path, name)), Scheduler(eng.sched.now)
            x = DexEngine(self.venue, c, eng.md, make_broker(c, eng.md, sched), sched, on_episode=store.append_episode,
                          on_fill_log=store.append_fill, written_ids=store.episode_ids())
            x.on_change = partial(lambda s, e: s.save(e.snapshot()), store, x)
            x.variant, x.fast, x.saved, x.variant_of = name, eng.fast, store.load(), eng
            x.usual = eng.usual if c.usual_hours else None
            eng.mirrors.append(x)

    def side_tasks(self, eng: DexEngine, rest: Rest, stop: asyncio.Event) -> list:
        return [run_lead(rest, eng, XYZ_NAMES, stop)] if any(e.cfg.requote == ON_LEAD for e in (eng, *eng.mirrors)) else []

    def conns(self, eng: DexEngine, markets: list[str]) -> list[VenueConn]:
        want = [(k, m) for k, m in self.names.items() if m in set(markets)]
        v = self.venue
        if v.name == "extended":
            return [VenueConn("extended_books", v, dict(want), eng, trades=False),
                    VenueConn("extended_trades", ExtendedTrades, dict(want), eng, books=False)]
        return [VenueConn(f"{v.name}{i // v.chunk}", v, dict(want[i:i + v.chunk]), eng) for i in range(0, len(want), v.chunk)]


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tbf.dexgap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("venue", choices=sorted(VENUES))
    ap.add_argument("command", choices=["check", "run", "report", "config"])
    ap.add_argument("--config")
    ap.add_argument("--state")
    ap.add_argument("--hours", type=float, default=0, help="report の期間 (0 = 全部)")
    ap.add_argument("--seconds", type=float, default=30, help="check で WebSocket を読む秒数")
    ap.add_argument("--metrics-port", type=int, default=0)
    a = ap.parse_args(argv)
    bot = "gap-" + a.venue
    config, state = a.config or f"{bot}.toml", a.state or f"data/{bot}/state.json"
    if a.command == "report":
        print(build_report(StateStore(state), a.hours))
        others = {p.parent.name: StateStore(p) for p in sorted((Path(state).parent / "variants").glob("*/state.json"))}
        if others:
            print(compare_report({"本体": StateStore(state), **others}, a.hours))
        return 0
    try:
        cfg = load_config(config)
        check_mode(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"{config}: {e}", file=sys.stderr)
        return 2
    if a.command == "config":
        print(f"{config}: OK (mode {cfg.mode}、ヘッジ先 {cfg.hedge_label}、片側 {cfg.order_usd:g} USD、±{cfg.gap_pct * 100:g}%)")
        return 0
    maker = DexMaker(VENUES[a.venue])
    if a.command == "check":
        return await cmd_check(cfg, a.seconds, maker)
    return await cmd_run(cfg, state, a.metrics_port, maker)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
