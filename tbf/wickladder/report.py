"""結果の記録 (CSV) と集計"""

from __future__ import annotations

import csv
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import Iterable

from tbf.wickladder.sim import Fill

COLUMNS = ["time"] + [f.name for f in fields(Fill)]


def append_csv(path: str | Path, r: Fill) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists() or p.stat().st_size == 0
    with p.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        if new:
            w.writeheader()
        row = asdict(r)
        row["time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r.ts))
        w.writerow({k: ("" if v is None else v) for k, v in row.items()})


def read_csv(path: str | Path, since_ts: float = 0.0) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    with p.open(newline="") as f:
        return [r for r in csv.DictReader(f) if float(r["ts"]) >= since_ts]


def placements_path(csv_path: str | Path) -> Path:
    p = Path(csv_path)
    return p.with_name(p.stem + "_placements.csv")


def append_placements(csv_path: str | Path, pair: str, ts: float, count: int) -> None:
    """注文を置いた・置き直した回数を足す (ガス代の見積もりに使う)"""
    p = placements_path(csv_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists() or p.stat().st_size == 0
    with p.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["ts", "pair", "count"])
        w.writerow([ts, pair, count])


def read_placements(csv_path: str | Path, since_ts: float = 0.0) -> dict[str, int]:
    p = placements_path(csv_path)
    out: dict[str, int] = {}
    if p.exists():
        with p.open(newline="") as f:
            for r in csv.DictReader(f):
                if float(r["ts"]) >= since_ts:
                    out[r["pair"]] = out.get(r["pair"], 0) + int(r["count"])
    return out


# 置き直し 1 回は「上下 2 本を外す + 置く」で tx 4 本、触れた 1 回は「外す + 手仕舞い」で tx 2 本と数える
TX_PER_PLACEMENT, TX_PER_TOUCH = 4, 2


def format_fill(r: Fill, quote: str) -> str:
    depth = r.extreme_price / r.center - 1
    back = "戻らず" if r.back_blocks < 0 else ("同じブロックで戻った" if r.back_blocks == 0 else f"{r.back_blocks} ブロック後に戻った")
    return (
        f"{r.pair} {r.side:4s} {r.outcome:7s} 深さ {depth:+.2%} ({r.hit_quote:,.0f} {quote}) {back} "
        f"残った約定 {r.filled_quote:,.2f} 損益 {r.pnl_quote:+.3f} (残る型なら {r.keep_pnl_quote:+.3f}) tx {r.tx}"
    )


def build_report(rows: Iterable[dict], placements: dict[str, int] | None = None, gas: dict[str, float] | None = None) -> str:
    """placements: 組 -> 置き直しの回数。gas: 組 -> tx 1 本のガス代 (その組のクオート建て)"""
    placements, gas = placements or {}, gas or {}
    by_pair: dict[str, list[dict]] = {name: [] for name in placements}
    for r in rows:
        by_pair.setdefault(r["pair"], []).append(r)
    if not by_pair:
        return "記録なし (注文に 1 回も触れなかった)"
    lines = ["損益は手数料込み・ガス代抜き (組のクオート建て)。「残る型」は、値段が戻っても約定が残る指値だった場合の上限の目安"]
    for pair, rs in sorted(by_pair.items()):
        n_place = placements.get(pair, 0)
        if not rs:
            lines.append(f"\n[{pair}] 注文に触れた 0 回、置き直し {n_place} 回")
            continue
        filled = [r for r in rs if r["outcome"] == "filled"]
        same = sum(1 for r in rs if r["back_blocks"] == "0")
        later = sum(1 for r in rs if int(r["back_blocks"]) > 0)
        pnl = [float(r["pnl_quote"]) for r in rs]
        keep = [float(r["keep_pnl_quote"]) for r in rs]
        lines.append(f"\n[{pair}] 注文に触れた {len(rs)} 回 (買い {sum(1 for r in rs if r['side'] == 'buy')} / 売り {sum(1 for r in rs if r['side'] == 'sell')})")
        lines.append(f"  値段の戻り: 同じブロック {same} 回 / 後のブロック {later} 回 / 回収まで戻らず {len(rs) - same - later} 回")
        lines.append(f"  回収のとき約定が残っていた: {len(filled)} 回、額の合計 {sum(float(r['filled_quote']) for r in filled):,.2f}")
        lines.append(f"  プールに置く指値: 合計 {sum(pnl):+.3f}、最悪 {min(pnl):+.3f}、最良 {max(pnl):+.3f}")
        lines.append(f"  残る型なら:       合計 {sum(keep):+.3f}、最悪 {min(keep):+.3f}、最良 {max(keep):+.3f}")
        if pair in placements:
            line = f"  置き直し {n_place} 回"
            if gas.get(pair):
                cost = gas[pair] * (TX_PER_PLACEMENT * n_place + TX_PER_TOUCH * len(rs))
                line += f"。ガス代の見積もり {cost:,.3f} → 引いた後: プールに置く {sum(pnl) - cost:+.3f} / 残る型 {sum(keep) - cost:+.3f}"
            lines.append(line)
    return "\n".join(lines)
