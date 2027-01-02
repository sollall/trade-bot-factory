"""Compare preselected gap percentages with independent $1,000 paper models.

Use a new output directory per experiment so a later grid cannot overwrite prior results.
"""

import argparse
import asyncio
from dataclasses import replace
from pathlib import Path

from tbf.astergap.__main__ import VERSIONS, run
from tbf.astergap.markets import load_config
from tbf.pdxgap.state import StateStore

DEFAULT_BP = (50, 100, 200, 300, 400, 450, 500, 600, 750)


def variants(cfg, root, cap, distances):
    if (
        cap <= 0
        or cap > cfg.max_open_usd
        or not 1 <= len(distances) <= 12
        or len(distances) != len(set(distances))
    ):
        raise ValueError("choose a positive size within max_open_usd and 1 to 12 unique distances")
    cases = []
    for bp in distances:
        case = replace(cfg, gap_pct=bp / 10000, order_usd=cap)
        case.validate()
        cases.append((case, root / f"{cap}usd-{bp}bp"))
    return cases


def show(root):
    paths = list(root.glob("*usd-*bp/state.json"))
    if not paths:
        raise SystemExit("まだ集計できる記録がありません")
    samples = []
    for path in paths:
        s = StateStore(path).load()
        if s.get("version") not in VERSIONS.values():
            raise ValueError(path)
        samples.append(s)
    print("市場 / 指値上限 / 乖離率 / 指値回数 / 保有 / 決済 / 除外 / 対象の純損益 / 保存時刻 UTC")
    for s in sorted(samples, key=lambda s: (s["config"]["order_usd"], s["config"]["gap_pct"])):
        st, cfg, tot = s["status"], s["config"], s["totals"]
        pnl = f"{tot['pnl']:+.2f}" if tot["episodes"] > tot["excluded_unknown"] else "未確定"
        print(
            st["venue"],
            cfg["order_usd"],
            f"{cfg['gap_pct']:.2%}",
            s["cumulative"].get("orders_placed", 0),
            st["open"],
            tot["episodes"],
            tot["excluded_unknown"],
            pnl,
            st["utc"],
        )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("run", "report"))
    ap.add_argument("--venue", choices=tuple(VERSIONS), default="aster")
    ap.add_argument("--dir", type=Path)
    ap.add_argument("--cap", type=int, default=1000)
    ap.add_argument("--bp", type=int, nargs="+", default=DEFAULT_BP)
    ap.add_argument("--seconds", type=int, default=300)
    args = ap.parse_args()
    name = "astergap" if args.venue == "aster" else "hlgap"
    root = args.dir or Path("data") / (name + "-thresholds")
    if args.command == "run":
        if args.seconds <= 0:
            ap.error("seconds must be positive")
        cfg = load_config(Path(f"gap-{args.venue}.toml"), args.venue)
        cases = variants(cfg, root, args.cap, args.bp)
        asyncio.run(run(cfg, root, args.seconds, args.venue, cases=cases))
    show(root)


if __name__ == "__main__":
    main()
