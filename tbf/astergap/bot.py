"""Continuous Aster or Hyperliquid paper bot. One official ledger per venue, hedged on Binance."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from tbf import promtext
from tbf.astergap.__main__ import VERSIONS, now_ms, run, status
from tbf.astergap.markets import load_config
from tbf.astergap.thresholds import variants
from tbf.pdxgap.account import CAPITAL_USD, PaperAccount
from tbf.pdxgap.metrics import paper_bot_metrics
from tbf.pdxgap.report import read_episodes
from tbf.pdxgap.state import StateStore

CAP = 1_000
GAPS_BP = (500, 550, 600)
PRIMARY_BP = 500
BOTS = {"aster": "astergap", "hyperliquid": "hlgap"}
VENUES = {"aster": "Aster", "hyperliquid": "Hyperliquid"}
NO_DATA_MS = 600_000


def plans(config, root, venue="aster"):
    cfg = load_config(config, venue)
    return variants(cfg, root, CAP, GAPS_BP if venue == "aster" else (PRIMARY_BP,))


class Monitor:
    """Stop on an extended data outage so the service can re-discover markets."""

    def __init__(self, venue="aster"):
        self.venue = venue
        self.primary = None
        self.snapshots = []
        self.last_good = None

    def prepare(self, engines):
        # Attach before restoring state. Secondary distances share the same
        # liquidity and must never appear in the portfolio a second time.
        if any(e.maker_venue != self.venue or e.cfg.mode != "paper" for e in engines):
            raise ValueError("paper venue mismatch")
        primary = [e for e in engines if e.cfg.gap_pct == PRIMARY_BP / 10000 and e.cfg.order_usd == CAP]
        if len(primary) != 1:
            raise ValueError("expected one primary paper ledger")
        self.primary = primary[0]
        self.primary.account = PaperAccount(self.primary.sched.now)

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
            output.metric(BOTS[self.venue] + "_" + name, help_, "gauge", values)
        if self.primary is not None:
            self._account_metrics(output)
        return output.text()

    def _account_metrics(self, output):
        e = self.primary
        now = now_ms()
        bot = BOTS[self.venue]
        labels = {"mode": "paper", "bot": bot}
        connected = any(
            e.broker.ready(m, now)
            and e.tradable(m) is None
            and e.md.ref_price(info, now, e.cfg.max_ref_age_sec * 1000) is not None
            for m, info in e.markets.items()
        )
        valid = paper_bot_metrics(
            output,
            e,
            now,
            bot=bot,
            venue=VENUES[self.venue],
            connected=connected,
            priced=all(e.account_mark(ep, now) is not None for ep in e.episodes.values()),
            errors=e.counters.get("hedge_failed") + e.counters.get("feed_disconnects"),
        )
        output.metric(
            "gap_paper_max_drawdown_ratio", "Maximum drawdown", "gauge", [(labels, e.account.max_dd)]
        )
        output.metric("gap_paper_equity_available", "All positions priced", "gauge", [(labels, int(valid))])
        if valid:
            output.metric(
                "gap_paper_open_pnl_usd", "Eligible open PnL", "gauge", [(labels, e.account.unrealized)]
            )
        positions = [
            ({**labels, "market": m, "venue": v}, qty)
            for m, ep in e.episodes.items()
            for v, qty in ((self.venue, ep.pdx_pos), ("binance", ep.bn_pos))
        ]
        output.metric("gap_paper_position_qty", "Positions by leg", "gauge", positions)


def open_pnl(snapshot):
    marks = snapshot["open_marks"].values()
    if any(v is None for v in marks):
        return None
    return sum(marks, 0.0)


async def serve(cases, port, venue="aster"):
    monitor = Monitor(venue)
    server = await promtext.serve(port, monitor.metrics) if port else None
    try:
        await run(cases[0][0], cases[0][1].parent, None, venue=venue, cases=cases, monitor=monitor)
    finally:
        if server:
            server.close()
            await server.wait_closed()


def inspect_case(cfg, folder, now, hours, venue="aster"):
    store = StateStore(folder / "state.json")
    state = store.load()
    if (
        state.get("version") != VERSIONS[venue]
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
    account = state.get("paper_account")
    mark = open_pnl(snap) if 0 <= age <= 120 else None
    equity = account["equity_usd"] if account and mark is not None else None
    return {
        "venue": venue,
        "capital_usd": account["capital_usd"] if account else None,
        "equity_usd": equity,
        "return_pct": (equity / account["capital_usd"] - 1) * 100 if equity is not None else None,
        "max_dd_pct": account["max_drawdown_ratio"] * 100 if account else None,
        "gap_bp": round(cfg.gap_pct * 10000),
        "health": health,
        "utc": snap["utc"],
        "started_utc": datetime.fromtimestamp(state["first_started_ms"] / 1000, UTC).isoformat(
            timespec="seconds"
        ),
        "symbols": snap["symbols"],
        "ready": snap["ready"],
        "orders": snap["orders"],
        "observed_markets": len(state["entry_samples"]),
        "open": snap["open"],
        "open_mark": mark,
        "positions": [
            dict(
                symbol=m,
                **{venue: ep["pdx_pos"]},
                binance=ep["bn_pos"],
                pending=ep["bn_pending"],
                held_hours=round((now - ep["t1"]) / 3600000, 2),
                flags=ep["flags"],
            )
            for m, ep in state["episodes"].items()
        ],
        "closed": len(episodes),
        "excluded": len(episodes) - len(valid),
        "realized": round(pnl, 6) if valid else None,
        "net_pct": round(pnl / notional * 100, 4) if notional else None,
        "wins": sum(r["pnl"] > 0 for r in valid),
        "hedge_failures": state["cumulative"].get("hedge_failed", 0),
    }


def report(cases, hours, as_json, venue="aster"):
    now = now_ms()
    rows = [inspect_case(cfg, folder, now, hours, venue) for cfg, folder in cases]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    period = f"直近{hours:g}時間の決済" if hours else "累計"
    print(f"{VENUES[venue]} paper / Binance  {CAP:,} USD  {period}  未決済は直近の保存時点")
    for r in rows:
        if r["capital_usd"] is not None:
            value = (
                "不明"
                if r["equity_usd"] is None
                else f"{r['equity_usd']:,.2f} USD ({r['return_pct']:+.2f}%)"
            )
            print(
                f"paper 口座 {r['gap_bp'] / 100:.1f}%  元本 {r['capital_usd']:,.0f} USD  "
                f"累計評価額 {value}  計測後最大 DD {r['max_dd_pct']:.2f}%"
            )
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
    ap.add_argument("--venue", choices=tuple(BOTS), default="aster")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--dir", type=Path)
    ap.add_argument("--metrics-port", type=int, default=0)
    ap.add_argument("--hours", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.hours < 0 or not 0 <= args.metrics_port <= 65535:
        ap.error("invalid period or port")
    bot = BOTS[args.venue]
    cases = plans(
        args.config or Path(bot + ".toml"), args.dir or Path("data") / (bot + "-paper"), args.venue
    )
    if args.command == "report":
        report(cases, args.hours, args.json, args.venue)
    else:
        print(
            f"paper 口座 {bot}  元本 {CAPITAL_USD:,.0f} USD  ±{PRIMARY_BP / 100:.1f}% のみ集計", flush=True
        )
        for cfg, folder in cases:
            print(
                f"{cfg.mode} {VENUES[args.venue]} {len(cfg.markets)}銘柄 {cfg.gap_pct:.1%} 片側{cfg.order_usd:g} 合計上限{cfg.max_open_usd:g} USDT {folder}",
                flush=True,
            )
        if args.command == "run":
            asyncio.run(serve(cases, args.metrics_port, args.venue))


if __name__ == "__main__":
    main()
