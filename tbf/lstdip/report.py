"""記録の集計"""

from __future__ import annotations

import sqlite3
import time
from typing import Iterable

from tbf.lstdip.store import RULES, Store
from tbf.promtext import Lines

BLOCKED = {"small": "ふだんから薄くて対象外", "thin": "その時の出口が薄い", "stale": "ふだんから発行元の価値より安い", "rich": "発行元の価値より 2% 安くない", "norate": "交換比率が読めない", "gas": "戻ってもガス代で負ける"}


def _ago(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.gmtime(ts))


def metrics(store: Store, last_ok: dict[str, float], sizes: Iterable[int] = ()) -> str:
    """Grafana 用の数字。last_ok はチェーンごとの、最後に読めた時刻。sizes の金額は、まだ売買が無くても 0 を出す"""
    out = Lines()
    out.metric("lstdip_last_ok_timestamp_seconds", "最後に全プールを読めた時刻", "gauge", [({"chain": c}, t) for c, t in sorted(last_ok.items())])
    n = store.rows("SELECT COUNT(*) n FROM status WHERE NOT has_ref OR NOT has_quote")[0]["n"]
    out.metric("lstdip_unwatched_routes", "基準か値段が無く、見張れていない数", "gauge", [({}, n)])
    small = {**dict.fromkeys(sizes, 0), **{x["size"]: x["n"] for x in store.rows("SELECT size, COUNT(*) n FROM excluded GROUP BY size")}}
    out.metric("lstdip_excluded_routes", "ふだんの厚みが足りず、いま対象から外している数", "gauge", [({"size": k}, n) for k, n in sorted(small.items())])
    trades: dict[int, list[sqlite3.Row]] = {s: [] for s in sizes}
    for t in store.rows("SELECT * FROM trades WHERE rules = ?", RULES):
        trades.setdefault(t["size"], []).append(t)
    rows = sorted(trades.items())
    out.metric("lstdip_trades_closed", "決済した回数 (paper)", "gauge", [({"size": k}, sum(1 for x in v if x["close_ts"])) for k, v in rows])
    out.metric("lstdip_trades_open", "保有中の件数 (paper)", "gauge", [({"size": k}, sum(1 for x in v if not x["close_ts"])) for k, v in rows])
    out.metric("lstdip_pnl_usd", "損益の合計。保有中はいま売った場合 (paper)", "gauge", [({"size": k}, sum(x["pnl_usd"] if x["close_ts"] else _now(x) for x in v)) for k, v in rows])
    out.metric("lstdip_spot_pnl_usd", "ETH・BTC の値動きも入れた損益の合計 (paper)", "gauge", [({"size": k}, sum(_spot(x) for x in v)) for k, v in rows])
    return out.text()


def _now(x: sqlite3.Row) -> float:
    """保有中のものを、いま全部売ったときの損益。売り先が無ければ全損。売りのガス代は買いと同じとみなす"""
    return ((x["last_mark"] or 0) - x["paid"]) * x["usd"] - 2 * x["open_gas_usd"]



def _spot(x: sqlite3.Row) -> float:
    """ETH・BTC の値動きも入れた損益。保有中はいま売った場合"""
    if x["close_ts"]:
        return x["spot_pnl_usd"]
    return (x["last_mark"] or 0) * (x["usd_now"] or 0) - x["paid"] * x["usd"] - 2 * x["open_gas_usd"]


def report(store: Store, sizes: list[int]) -> str:
    out = ["時刻は UTC。金額は paper (実際の注文はしていない)", ""]
    for p in store.rows("SELECT chain, SUM(ok) ok, SUM(failed) ng, MIN(hour) a, MAX(hour) b, (SELECT last_error FROM polls q WHERE q.chain = p.chain AND last_error IS NOT NULL ORDER BY hour DESC LIMIT 1) err FROM polls p GROUP BY chain"):
        out.append(f"{p['chain']}: 読めた {p['ok']} 回 / 失敗 {p['ng']} 回 ({_ago(p['a'] * 3600)} 〜 {_ago(p['b'] * 3600)})" + (f" 直近の失敗例: {p['err'][:80]}" if p["err"] else ""))
    bad = store.rows("SELECT * FROM status WHERE NOT has_ref OR NOT has_quote ORDER BY route")
    if bad:
        out.append(f"見張れていない {len(bad)} 通り: " + ", ".join(x["route"].split(":", 2)[2] + " " + x["route"].split(":")[1][:10] + (" (基準なし)" if not x["has_ref"] else " (値段なし)") for x in bad))
    # 設定から外した金額も、記録があれば出す
    for size in sorted(set(sizes) | {x["size"] for x in store.rows("SELECT DISTINCT size FROM trades")}):
        s = store.rows("SELECT * FROM signals WHERE size = ? AND result IS NOT NULL AND result != 'lost'", size)
        lost = store.rows("SELECT COUNT(*) n FROM signals WHERE size = ? AND result = 'lost'", size)[0]["n"]
        every = store.rows("SELECT * FROM trades WHERE size = ? ORDER BY open_ts, disc DESC", size)
        t = [x for x in every if x["rules"] == RULES]
        old = [x for x in every if x["rules"] != RULES]
        done = [x for x in t if x["close_ts"]]
        first = sum(1 for x in s if x["first_disc"] is not None and x["first_disc"] >= 0.02)
        filled = sum(1 for x in s if x["result"] == "open")
        out += ["", f"== 1 回 ${size}"]
        out.append(f"合図 {len(s)} 回 → その瞬間なら全量買えた {first} 回 → 約 24 秒後でも買えた {filled} 回" + (f" (ほかに、停止で結果を見られなかった合図 {lost} 回)" if lost else ""))
        cut = store.rows("SELECT route FROM excluded WHERE size = ? ORDER BY route", size)
        if cut:
            out.append(f"ふだんの厚みが足りず、いま対象外 {len(cut)} 通り: " + ", ".join(f"{x['route'].split(':', 2)[2]} {x['route'].split(':')[1][:10]}" for x in cut))
        no = {k: n for k in BLOCKED if (n := sum(x["result"] == k for x in s))}
        if no:
            out.append("値段は足りたが見送った: " + "、".join(f"{BLOCKED[k]} {n} 回" for k, n in no.items()))
        pnl = [x["pnl_usd"] for x in done]
        gas = sum(x["open_gas_usd"] + x["close_gas_usd"] for x in done)
        out.append(f"決済 {len(done)} 回 合計 {sum(pnl):+.1f} ドル (うちガス代 {gas:.1f}) 負け {sum(x < 0 for x in pnl)} 回 最悪 {min(pnl, default=0):+.1f} ドル")
        if done:
            moved = sum(x["sold_pool"] != x["route"].split(":")[1] for x in done)
            out.append(f"ETH・BTC の値動きも入れると {sum(_spot(x) for x in done):+.1f} ドル。買ったのと別のプールで売った {moved} 回")
        if old:
            gone = [x for x in old if x["close_ts"]]
            out.append(f"(前の決まりで買った {len(old)} 件は上に入れていない。決済 {len(gone)} 回 {sum(x['pnl_usd'] for x in gone):+.1f} ドル、保有中 {len(old) - len(gone)} 件 {sum(_now(x) for x in old if not x['close_ts']):+.1f} ドル)")
        held = [x for x in t if not x["close_ts"]]
        if held:  # 売り先が無いものは、価値 0 (全損) として数える
            out.append(f"保有中 {len(held)} 件 いま売ると {sum(_now(x) for x in held):+.1f} ドル (うち売り先なし {sum(not x['last_mark'] for x in held)} 件)")
        # 同じ暴落で複数のプールが同時に当たるので、資金 1 つで順番に取った場合も出す
        free, one = 0, []
        for x in t:
            if x["open_ts"] >= free:
                one.append(x)
                free = x["close_ts"] or 1 << 62
        out.append(f"資金 1 つで順番に取ると: {len([x for x in one if x['close_ts']])} 回 {sum(x['pnl_usd'] for x in one if x['close_ts']):+.1f} ドル" + "".join(f"、保有中 1 件 {_now(x):+.1f} ドル" for x in one if not x["close_ts"]))
        for x in t[-20:]:
            state = f"{x['reason']} {x['pnl_usd']:+.1f} ドル" if x["close_ts"] else ("売り先なし" if x["reason"] == "stuck" or x["last_mark"] is None else f"保有中 (いま売ると {_now(x):+.1f} ドル)")
            chain, pool, pair = x["route"].split(":", 2)
            out.append(f"  {_ago(x['open_ts'])} {chain} {pair} {pool[:10]} 割引 {x['disc']:.2%} {state}")
    return "\n".join(out)
