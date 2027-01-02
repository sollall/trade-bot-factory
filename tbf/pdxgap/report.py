"""run が残した記録 (episodes.jsonl・gaps.jsonl と状態のファイル) の集計"""

from __future__ import annotations

import statistics
import time

from tbf.pdxgap.state import StateStore, read_jsonl


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))]


def read_episodes(store: StateStore) -> list[dict]:
    """episodes.jsonl を ID で重複を除いて読む (状態を書く前に落ちて足し直した行があっても 1 回だけ数える)"""
    seen: dict[str, dict] = {}
    for e in read_jsonl(store.episodes_path):
        seen[e.get("id") or str(len(seen))] = e
    return list(seen.values())


def build_report(store: StateStore, hours: float = 0.0, now: float | None = None) -> str:
    now = time.time() if now is None else now
    since_ms = (now - hours * 3600) * 1000 if hours > 0 else 0
    eps = [e for e in read_episodes(store) if (e.get("closed_at") or 0) >= since_ms]
    state = store.load()
    lines = [
        f"期間: {'全部' if hours <= 0 else f'直近 {hours:g} 時間'} (損益は USD。手数料・資金調達込み。"
        "ヘッジの値段が分からない取得は損益から外して別に数える)"
    ]
    counted = [e for e in eps if not e.get("pnl_excluded")]
    excluded = [e for e in eps if e.get("pnl_excluded")]
    if not eps:
        lines.append("閉じ終わった取得: 0 件")
    else:
        lines.append(f"閉じ終わった取得: {len(eps)} 件 (損益に数えた {len(counted)} / ヘッジの値段が分からず外した {len(excluded)})")
        if counted:
            pnl = [e["pnl"] for e in counted]
            lines.append(f"  損益 合計 {sum(pnl):+,.2f} / 最悪 {min(pnl):+,.2f} / 最良 {max(pnl):+,.2f} (勝ち {sum(1 for x in pnl if x > 0)})")
            lines.append(
                f"  手数料 {sum(e['fees'] for e in counted):,.2f}、資金調達 {sum(e['funding_pdx'] + e['funding_bn'] for e in counted):+,.2f}、"
                f"取得の額 {sum(e['entry_usd'] for e in counted):,.0f}、最大の持ち高 {max(e['max_usd'] for e in counted):,.0f}"
            )
            by: dict[str, list[float]] = {}
            for e in counted:
                by.setdefault(e["market"], []).append(e["pnl"])
            other = [e["pnl"] for e in counted if ":" in e["market"]]
            if other:
                lines.append(f"  コイン {sum(pnl) - sum(other):+,.2f} ({len(pnl) - len(other)} 件) / 株・商品など {sum(other):+,.2f} ({len(other)} 件)")
            top = sorted(by.items(), key=lambda kv: -sum(kv[1]))
            lines.append("  銘柄別 (損益の大きい順): " + ", ".join(f"{m} {sum(v):+,.2f} ({len(v)} 件)" for m, v in top[:10]))
            if len(top) > 3:
                lines.append(f"  上位 3 銘柄を除くと: {sum(sum(v) for _, v in top[3:]):+,.2f}")
        holds = [e["hold_sec"] for e in eps]
        lines.append(f"  閉じるまで: 中央値 {statistics.median(holds) / 60:,.1f} 分 / 90% 点 {_pct(holds, 0.9) / 60:,.1f} 分")
        ahead = [e["ahead_at_entry"] for e in eps if e.get("ahead_at_entry") is not None]
        if ahead:
            lines.append(
                f"  最初の約定の指値の先客 (記録だけ。取得からは引いていない): 中央値 {statistics.median(ahead):,.4g} 枚、"
                f"測れなかった {len(eps) - len(ahead)} 件"
            )
        flags: dict[str, int] = {}
        for e in eps:
            for f in e.get("flags", []):
                flags[f] = flags.get(f, 0) + 1
        if flags:
            lines.append("  印: " + ", ".join(f"{k} {v} 件" for k, v in sorted(flags.items())))
        alt = [e["alt_diff"] for e in counted if e.get("alt_diff") is not None]
        if alt:
            lines.append(
                f"  同じヘッジを Binance でしていたら: 合計 {sum(alt):+,.2f} USD の差 (プラスなら Binance の方が良かった。資金調達は含めない)、"
                f"比べられた {len(alt)} / {len(counted)} 件"
            )
        unk = sum(e.get("bn_funding_unknown", 0) for e in eps)
        if unk:
            lines.append(f"  ヘッジ先の資金調達で率が分からなかった精算: {unk} 回 (損益に入れていない)")
    open_eps = state.get("episodes", {})
    lines.append(f"閉じていない取得: {len(open_eps)} 件")
    for m, e in sorted(open_eps.items()):
        age = (now * 1000 - e["t1"]) / 3_600_000
        side = e["side"] if isinstance(e["side"], str) else ("buy" if e["side"] > 0 else "sell")
        lines.append(
            f"  {m}: {side} 残り {e['pdx_pos']:g} (ヘッジ {e['bn_pos']:g})、{age:,.1f} 時間、確定分の現金 {e['cash'] - e['fees']:+,.2f}、"
            f"印 {', '.join(e.get('flags', [])) or 'なし'}"
        )
    t = state.get("totals")
    if t:
        lines.append(f"通算 (起動をまたいで): {t['episodes']} 件、損益 {t['pnl']:+,.2f} (外した {t.get('excluded_unknown', 0)} 件)")
        lines.append(
            f"遅れて届いた約定: 指値が閉じたあと (時刻は効いていた間なので数えた) {t.get('late_fills', 0)} 件 {t.get('late_fill_usd', 0):,.2f} USD、"
            f"取得が閉じたあとの出口 (数えていない) {t.get('orphan_fills', 0)} 件 {t.get('orphan_fill_usd', 0):,.2f} USD"
        )
    account = state.get("paper_account")
    if account:
        capital, equity = account["capital_usd"], account["equity_usd"]
        summary = f"paper 口座 (保存時点、期間指定に関係なく累計): 元本 {capital:,.2f} USD"
        if equity is None:
            summary += "、評価額不明"
        else:
            summary += (f"、評価額 {equity:,.2f}、未決済 {account['unrealized_usd']:+,.2f}"
                        f"、リターン {equity / capital - 1:+.2%}、DD {1 - equity / account['peak_equity_usd']:.2%}")
        lines.append(summary + f"、計測開始後の最大 DD {account['max_drawdown_ratio']:.2%}")
    gaps = [g for g in read_jsonl(store.gaps_path) if g.get("to", 0) >= since_ms]
    if gaps:
        lines.append(
            f"約定のチャンネルの欠損: {len(gaps)} 区間、合計 {sum(g['sec'] for g in gaps):,.0f} 秒 (その間は約定を作っていない)。"
            f"持ち高があった間の欠損 {sum(1 for g in gaps if g.get('open_episode'))} 区間"
        )
    return "\n".join(lines)


def legs(e: dict) -> tuple[float, float] | None:
    """閉じた取得 1 件の (入口で取れた差, 出口の差) USD。手数料と資金調達は入れない。約定の記録が足りなければ None"""
    sign = 1 if e["side"] in ("buy", 1) else -1
    sums = {"entry": [0.0, 0.0], "exit": [0.0, 0.0]}   # (数量 × 値段 の合計: 指値の側, ヘッジの側)
    for f in e.get("fills", []):
        buy = f["side"] == "buy"
        hedge = f["role"] == "hedge"
        leg = "entry" if (buy != hedge) == (sign > 0) else "exit"
        sums[leg][hedge] += f["qty"] * f["px"]
    if not all(v > 0 for pair in sums.values() for v in pair):
        return None
    return sign * (sums["entry"][1] - sums["entry"][0]), sign * (sums["exit"][0] - sums["exit"][1])


def compare_report(stores: dict[str, StateStore], hours: float = 0.0, now: float | None = None) -> str:
    """置き直し方ごとの成績を 1 行ずつ。差は取得の額に対する割合"""
    since = ((time.time() if now is None else now) - hours * 3600) * 1000 if hours > 0 else 0
    lines = ["置き直し方の比較 (A = 5 秒ごと、B = Hyperliquid が動いたら、C = Binance も見る。ms は取り消しが効くまでの遅れの仮定)"]
    for name, store in stores.items():
        eps = [e for e in read_episodes(store) if (e.get("closed_at") or 0) >= since and not e.get("pnl_excluded")]
        opened = len(store.load().get("episodes", {}))
        if not eps:
            lines.append(f"  {name:>8}: 閉じた 0 件、閉じていない {opened} 件")
            continue
        got = [(e, x) for e in eps if (x := legs(e)) is not None]
        usd = sum(e["entry_usd"] for e, _ in got)
        gains = (f"入口の差 {sum(x[0] for _, x in got) / usd * 100:+.2f}%、出口の差 {sum(x[1] for _, x in got) / usd * 100:+.2f}%" if usd else "差は不明")
        lines.append(f"  {name:>8}: 閉じた {len(eps)} 件、損益 {sum(e['pnl'] for e in eps):+,.2f} USD、取得の額 {sum(e['entry_usd'] for e in eps):,.0f}、"
                     f"勝ち {sum(e['pnl'] > 0 for e in eps)}、{gains}、閉じていない {opened} 件")
    return "\n".join(lines)
