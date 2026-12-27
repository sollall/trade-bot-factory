"""Continuous Aster/Binance paper bot. One set of public feeds, three isolated ledgers."""

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from tbf import promtext
from tbf.astergap.__main__ import VERSION, now_ms, run, status
from tbf.astergap.markets import load_config
from tbf.astergap.thresholds import variants
from tbf.pdxgap.report import read_episodes
from tbf.pdxgap.state import StateStore

CAP = 1_000
GAPS_BP = (500, 550, 600)
DEFAULT_ROOT = Path("data/astergap-paper")
NO_DATA_MS = 600_000


def plans(config, root):
    cfg = load_config(config)
    return variants(cfg, root, CAP, GAPS_BP)


class Monitor:
    """Stop on an extended data outage so the service can re-discover markets."""

    def __init__(self):
        self.snapshots = []
        self.last_good = None

    def __call__(self, engines):
        self.snapshots = [status(e) for e in engines]
        t = self.snapshots[0]["updated_ms"]
        if self.last_good is None or all(s["feed_connected"] and s["ready"] for s in self.snapshots):
            self.last_good = t
        if t - self.last_good >= NO_DATA_MS:
            raise RuntimeError("10分間、両市場の有効な価格が揃いませんでした")

    def metrics(self):
        output = promtext.Lines()
        for name, help_, getter in (
            ("connected", "Public streams connected", lambda s: int(s["feed_connected"])),
            (
                "sample_time_seconds",
                "Last local observation in Unix seconds",
                lambda s: s["updated_ms"] / 1000,
            ),
            ("ready_markets", "Markets with fresh references", lambda s: s["ready"]),
            ("orders", "Open simulated orders", lambda s: s["orders"]),
            ("positions", "Unfinished episodes including both legs", lambda s: s["open"]),
            ("closed", "Closed episodes including exclusions", lambda s: s["closed"]),
            ("excluded", "Closed episodes excluded from PnL", lambda s: s["excluded"]),
            (
                "realized_usdt",
                "Eligible closed paper PnL after fees and estimated funding",
                lambda s: s["paper_net"],
            ),
            ("open_mark_usdt", "Mark PnL for open episodes, including flagged ones", open_pnl),
            (
                "hedge_failures",
                "Hedge failures since process start",
                lambda s: s["session"].get("hedge_failed", 0),
            ),
        ):
            values = []
            for s in self.snapshots:
                val = getter(s)
                if val is not None:
                    values.append(({"gap_bp": round(s["gap_pct"] * 10000), "mode": "paper"}, val))
            output.metric("astergap_" + name, help_, "gauge", values)
        return output.text()


def open_pnl(snapshot):
    marks = snapshot["open_marks"].values()
    if any(v is None for v in marks):
        return None
    return sum(marks, 0.0)


async def serve(cases, port):
    monitor = Monitor()
    server = await promtext.serve(port, monitor.metrics) if port else None
    try:
        await run(cases[0][0], cases[0][1].parent, None, venue="aster", cases=cases, monitor=monitor)
    finally:
        if server:
            server.close()
            await server.wait_closed()


def inspect_case(cfg, folder, now, hours):
    store = StateStore(folder / "state.json")
    state = store.load()
    if (
        state.get("version") != VERSION
        or state["config"]["gap_pct"] != cfg.gap_pct
        or state["config"]["order_usd"] != CAP
    ):
        raise ValueError(f"ペーパー記録を確認できません {folder}")
    snap = state["status"]
    since = now - hours * 3_600_000 if hours else 0
    episodes = {r["id"]: r for r in read_episodes(store) + state["outbox"] if r["closed_at"] >= since}
    valid = [r for r in episodes.values() if not r["pnl_excluded"]]
    pnl = sum(r["pnl"] for r in valid)
    notional = sum(r["entry_usd"] for r in valid)
    age = (now - snap["updated_ms"]) / 1000
    health = (
        "更新停止"
        if age > 120
        else "配信待ち"
        if not snap["feed_connected"]
        else "価格待ち"
        if not snap["ready"]
        else "受信中"
    )
    return dict(
        gap_bp=round(cfg.gap_pct * 10000),
        health=health,
        utc=snap["utc"],
        started_utc=datetime.fromtimestamp(state["first_started_ms"] / 1000, timezone.utc).isoformat(
            timespec="seconds"
        ),
        symbols=snap["symbols"],
        ready=snap["ready"],
        orders=snap["orders"],
        observed_markets=len(state["entry_samples"]),
        open=snap["open"],
        open_mark=open_pnl(snap) if age <= 120 else None,
        positions=[
            dict(
                symbol=m,
                aster=ep["pdx_pos"],
                binance=ep["bn_pos"],
                pending=ep["bn_pending"],
                held_hours=round((now - ep["t1"]) / 3600000, 2),
                flags=ep["flags"],
            )
            for m, ep in state["episodes"].items()
        ],
        closed=len(episodes),
        excluded=len(episodes) - len(valid),
        realized=round(pnl, 6) if valid else None,
        net_pct=round(pnl / notional * 100, 4) if notional else None,
        wins=sum(r["pnl"] > 0 for r in valid),
        hedge_failures=state["cumulative"].get("hedge_failed", 0),
    )


def report(cases, hours, as_json):
    now = now_ms()
    rows = [inspect_case(cfg, folder, now, hours) for cfg, folder in cases]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    period = f"直近{hours:g}時間の決済" if hours else "累計"
    print(f"Aster paper / Binance  {CAP:,} USDT  {period}  未決済は直近の保存時点")
    print(
        "乖離率  状態  価格有効/対象  指値  保有  決済  除外  対象の純損益  入口額比  未決済の評価  保存時刻"
    )
    for r in rows:
        net = "未確定" if r["realized"] is None else f"{r['realized']:+.4f}"
        rate = "—" if r["net_pct"] is None else f"{r['net_pct']:+.3f}%"
        mark = "不明" if r["open_mark"] is None else f"{r['open_mark']:+.4f}"
        print(
            f"{r['gap_bp'] / 100:.1f}%  {r['health']}  {r['ready']}/{r['symbols']}  {r['orders']}  {r['open']}  {r['closed']}  {r['excluded']}  {net}  {rate}  {mark}  {r['utc']}"
        )
        for pos in r["positions"]:
            print("  ", pos)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("config", "run", "report"))
    ap.add_argument("--config", type=Path, default=Path("astergap.toml"))
    ap.add_argument("--dir", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--metrics-port", type=int, default=0)
    ap.add_argument("--hours", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.hours < 0 or not 0 <= args.metrics_port <= 65535:
        ap.error("invalid period or port")
    cases = plans(args.config, args.dir)
    if args.command == "report":
        report(cases, args.hours, args.json)
    else:
        for cfg, folder in cases:
            print(
                f"{cfg.mode} Aster {len(cfg.markets)}銘柄 {cfg.gap_pct:.1%} 片側{cfg.order_usd:g} 合計上限{cfg.max_open_usd:g} USDT {folder}",
                flush=True,
            )
        if args.command == "run":
            asyncio.run(serve(cases, args.metrics_port))


if __name__ == "__main__":
    main()
