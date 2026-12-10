"""置きっぱなしの指値 (はしご) の仮想売買 (tbf/wickladder/sim.py)"""

import math

import pytest

from tbf.wickladder.config import load_config
from tbf.wickladder.report import append_csv, build_report, read_csv
from tbf.wickladder.sim import Fill, LadderSim, Params, with_overrides

FEE = 0.003


def make(**over) -> tuple[list[Fill], LadderSim]:
    out: list[Fill] = []
    # 既定: 基準 100、買いは 97〜99、売りは 101〜103、見てから着くまで 10 秒
    params = with_overrides(Params(order_amount=100.0, offset_pct=0.01, width_pct=0.02, react_delay_sec=10.0, unwind_cost_pct=0.0), over)
    sim = LadderSim(params, "T", FEE, out.append)
    sim.on_ref(0, 100.0)
    sim.on_thin(20, 100.0)
    return out, sim


def test_no_fill_when_price_stays_inside():
    out, sim = make()
    sim.on_thin(30, 99.5, block=3)
    sim.on_thin(40, 100.8, block=4)
    sim.on_time(1000)
    assert out == [] and sim.placements == 1


def test_buy_fills_fully_and_unwinds_at_reference():
    out, sim = make()
    sim.on_thin(30, 96.0, block=3, tx="0xa")
    sim.on_time(1000)
    (r,) = out
    assert (r.side, r.outcome, r.back_blocks, r.tx) == ("buy", "filled", -1, "0xa")
    assert r.filled_quote == pytest.approx(100.0)
    # 幅を通り抜けたときの平均の値段は、両端の相乗平均
    assert r.entry_price == pytest.approx(math.sqrt(97 * 99))
    alt = 100.0 / r.entry_price
    assert r.pnl_quote == pytest.approx(alt * 100.0 - 100.0 + FEE * 100.0)
    assert r.keep_pnl_quote == pytest.approx(alt * 100.0 - 100.0)


def test_sell_fills_on_the_way_up():
    out, sim = make()
    sim.on_thin(30, 104.0, block=3)
    sim.on_time(1000)
    (r,) = out
    assert (r.side, r.outcome) == ("sell", "filled")
    assert r.entry_price == pytest.approx(math.sqrt(101 * 103))
    # 100 クオートぶんのアルト (基準で 1 枚) を売って、基準の値段で買い戻す
    assert r.filled_quote == pytest.approx(r.entry_price)
    assert r.keep_pnl_quote == pytest.approx(r.entry_price - 100.0)


def test_bounced_when_price_returns_before_withdrawal():
    out, sim = make()
    sim.on_thin(30, 96.0, block=3)
    sim.on_thin(30, 100.0, block=3)  # 同じブロックで戻された
    sim.on_time(1000)
    (r,) = out
    assert (r.outcome, r.back_blocks, r.filled_quote) == ("bounced", 0, 0.0)
    assert r.touched_quote == pytest.approx(100.0)
    # 行きと戻りの手数料だけ入る
    assert r.pnl_quote == pytest.approx(2 * FEE * 100.0)
    # 約定が残る型なら、ヒゲの値段で買えていた
    assert r.keep_pnl_quote > 1.5


def test_back_blocks_counts_later_block():
    out, sim = make()
    sim.on_thin(30, 96.0, block=3)
    sim.on_thin(36, 99.5, block=5)
    sim.on_time(1000)
    assert out[0].back_blocks == 2


def test_partial_fill_when_price_stops_inside_range():
    out, sim = make()
    sim.on_thin(30, 98.0, block=3)
    sim.on_time(1000)
    (r,) = out
    assert r.outcome == "filled" and 0 < r.filled_quote < 100.0
    assert 98.0 < r.entry_price < 99.0


def test_reference_moving_in_same_block_is_not_seen():
    # 基準も一緒に下がっていた場合: 注文は古い基準のままなので、高値づかみになる
    out, sim = make()
    sim.on_ref(30, 95.0)
    sim.on_thin(30, 96.0, block=3)
    sim.on_time(1000)
    (r,) = out
    assert r.center == 100.0 and r.ref_at_touch == 95.0
    assert r.pnl_quote < 0


def test_recenter_follows_reference_after_delay():
    out, sim = make()
    sim.on_ref(30, 110.0)
    sim.on_thin(35, 104.0, block=3)  # まだ見えていない。古い売り注文 (101〜103) に刺さる
    sim.on_time(1000)
    assert out[0].side == "sell" and out[0].pnl_quote < 0
    # 回収の後は、新しい基準で置き直す
    sim.on_thin(1001, 110.0, block=100)
    assert sim.center == 110.0 and sim.placements == 2


def test_side_is_not_placed_when_price_is_already_through():
    out: list[Fill] = []
    sim = LadderSim(Params(react_delay_sec=10.0), "T", FEE, out.append)
    sim.on_ref(0, 100.0)
    sim.on_thin(20, 96.0)  # 薄いプールが最初から安い。買いの注文は片側では置けない
    sim.on_thin(30, 95.0, block=3)
    sim.on_time(1000)
    assert out == [] and not sim.buy_on and sim.sell_on


def test_share_with_existing_liquidity():
    out, sim = make()
    mine = 100.0 / (math.sqrt(99) - math.sqrt(97))
    # 既存の流動性が自分と同じ量なら、取り分は半分
    sim.on_thin(30, 96.0, block=3, quote_amount=mine * (math.sqrt(100) - math.sqrt(96)))
    sim.on_time(1000)
    assert out[0].filled_quote == pytest.approx(50.0)


def test_no_orders_until_reference_is_seen():
    out: list[Fill] = []
    sim = LadderSim(Params(react_delay_sec=10.0), "T", FEE, out.append)
    sim.on_ref(0, 100.0)
    sim.on_thin(5, 100.0)
    sim.on_thin(6, 90.0, block=1)  # 基準はまだ見えていない
    sim.on_time(1000)
    assert out == [] and sim.center is None


def test_csv_roundtrip_and_report(tmp_path):
    out, sim = make()
    sim.on_thin(30, 96.0, block=3)
    sim.on_thin(30, 100.0, block=3)
    sim.on_thin(100, 104.0, block=9)
    sim.on_time(1000)
    path = tmp_path / "x.csv"
    for r in out:
        append_csv(path, r)
    rows = read_csv(path)
    assert [r["outcome"] for r in rows] == ["bounced", "filled"]
    text = build_report(rows)
    assert "注文に触れた 2 回" in text and "同じブロック 1 回" in text
    assert "記録なし" in build_report([])


def test_repo_config_loads():
    cfg = load_config("wickladder.toml", {"order_amount": "5"})
    assert cfg.pairs and all(p.thin != p.ref and p.chain in cfg.rpc for p in cfg.pairs)
    # --set は置き方の上にもかかる
    assert all(prm.order_amount == 5 for p in cfg.pairs for _, prm in p.sims())


CFG = """
variants = [ { name = "a", offset_pct = 0.02 }, { name = "b" } ]
[params]
order_amount = 100
offset_pct = 0.03
[rpc]
x = "http://x"
[[pairs]]
name = "P"
chain = "x"
thin = "0xAA"
ref = "0xBB"
quote = "0xCC"
params = { order_amount = 7 }
[[pairs]]
name = "Q"
chain = "x"
thin = "0x11"
ref = "0x22"
quote = "0x33"
variants = [ { name = "only", width_pct = 0.05 } ]
[[pairs]]
name = "OFF"
chain = "x"
thin = "0x44"
ref = "0x55"
quote = "0x66"
enabled = false
"""


def test_config_variants_and_enabled(tmp_path):
    path = tmp_path / "w.toml"
    path.write_text(CFG)
    cfg = load_config(path)
    assert [p.name for p in cfg.pairs] == ["P", "Q"]
    p, q = cfg.pairs
    # 全体の既定の置き方を、組の params の上に重ねる
    assert [(n, prm.offset_pct, prm.order_amount) for n, prm in p.sims()] == [("P/a", 0.02, 7.0), ("P/b", 0.03, 7.0)]
    assert [(n, prm.width_pct) for n, prm in q.sims()] == [("Q/only", 0.05)]
    assert p.thin == "0xaa" and p.ref_quote == "0xcc"


def test_config_without_variants_uses_pair_name(tmp_path):
    path = tmp_path / "w.toml"
    path.write_text(CFG.replace('variants = [ { name = "a", offset_pct = 0.02 }, { name = "b" } ]\n', ""))
    p = load_config(path).pairs[0]
    assert [n for n, _ in p.sims()] == ["P"]


def test_config_variants_under_params_is_explained(tmp_path):
    path = tmp_path / "w.toml"
    path.write_text(CFG.replace('variants = [ { name = "a", offset_pct = 0.02 }, { name = "b" } ]\n[params]\n', '[params]\nvariants = []\n'))
    with pytest.raises(ValueError, match="先頭"):
        load_config(path)


@pytest.mark.parametrize("bad", ['{ offset_pct = 0.02 }', '{ name = "a/b" }', '{ name = "a" }, { name = "a" }', '{ name = "a", nope = 1 }'])
def test_config_rejects_bad_variants(tmp_path, bad):
    path = tmp_path / "w.toml"
    path.write_text(CFG.replace('{ name = "only", width_pct = 0.05 }', bad))
    with pytest.raises(ValueError):
        load_config(path)


def test_params_validate():
    with pytest.raises(ValueError):
        Params(offset_pct=0.6, width_pct=0.5).validate()
    with pytest.raises(ValueError):
        with_overrides(Params(), {"nope": 1})


def test_placements_and_gas_estimate_in_report(tmp_path):
    from tbf.wickladder.report import append_placements, read_placements

    out, sim = make()
    sim.on_thin(30, 96.0, block=3)
    sim.on_time(1000)
    path = tmp_path / "x.csv"
    append_csv(path, out[0])
    append_placements(path, "T", 10.0, 3)
    append_placements(path, "T", 2000.0, 2)
    append_placements(path, "IDLE", 2000.0, 1)
    assert read_placements(path) == {"T": 5, "IDLE": 1}
    assert read_placements(path, since_ts=100.0) == {"T": 2, "IDLE": 1}
    text = build_report(read_csv(path), read_placements(path), {"T": 0.1})
    # 置き直し 5 回 × tx 4 本 + 触れた 1 回 × tx 2 本 = 22 本
    assert "置き直し 5 回" in text and "ガス代の見積もり 2.200" in text
    assert "[IDLE] 注文に触れた 0 回、置き直し 1 回" in text


def _runner(tmp_path, cfg):
    from tbf.wickladder.__main__ import PairRunner
    from tbf.wickladder.chain import PoolInfo

    info = PoolInfo(address="0x0", quote_is_token0=False, fee=3000, price_scale=1.0, quote_decimals=6)
    return PairRunner(cfg, None, info, info, str(tmp_path / "r.csv"), 500)


def test_runner_applies_new_config_without_restart(tmp_path):
    path = tmp_path / "w.toml"
    path.write_text(CFG)
    p = load_config(path).pairs[0]
    r = _runner(tmp_path, p)
    assert set(r.ladders) == {"P/a", "P/b"}
    # 値段を見せて、P/a (基準から 2%) に約定を持たせる
    r.last_ref, r.last_thin = (0.0, 100.0), (20.0, 100.0)
    for lad in r.ladders.values():
        lad.sim.on_ref(0, 100.0)
        lad.sim.on_thin(20, 100.0)
        lad.sim.on_thin(30, 97.5, block=3)
    assert r.ladders["P/a"].sim.pos is not None and r.ladders["P/b"].sim.pos is None

    # a の距離を変え、b を消し、c を足す
    path.write_text(CFG.replace('{ name = "a", offset_pct = 0.02 }, { name = "b" }', '{ name = "a", offset_pct = 0.025 }, { name = "c" }'))
    notes = r.apply(load_config(path).pairs[0])
    assert set(r.ladders) == {"P/a", "P/c"}
    assert any("P/a のパラメータを変えた" in n for n in notes) and any("P/b を畳んだ" in n for n in notes) and any("P/c を足した" in n for n in notes)
    # 変える前に持っていた約定は記録してから畳む
    rows = read_csv(tmp_path / "r.csv")
    assert [row["pair"] for row in rows] == ["P/a"]
    # 足した置き方は、最後に見た値段ですぐ置ける
    assert r.ladders["P/c"].sim.center == 100.0
    assert r.ladders["P/a"].params.offset_pct == 0.025


def test_runner_close_records_open_position(tmp_path):
    path = tmp_path / "w.toml"
    path.write_text(CFG)
    r = _runner(tmp_path, load_config(path).pairs[0])
    lad = r.ladders["P/b"]
    lad.sim.on_ref(0, 100.0)
    lad.sim.on_thin(20, 100.0)
    lad.sim.on_thin(30, 96.0, block=3)
    r.close()
    assert r.ladders == {}
    assert [row["pair"] for row in read_csv(tmp_path / "r.csv")] == ["P/b"]
    from tbf.wickladder.report import read_placements
    assert read_placements(tmp_path / "r.csv") == {"P/b": 1}


def test_pool_price_orientation():
    from tbf.wickladder.chain import Q96, PoolInfo

    # 生の値段 (token1/token0) = 4、桁の補正なし
    sp = 2 * Q96
    assert PoolInfo("0x0", False, 3000, 1.0, 6).price(sp) == pytest.approx(4.0)
    # クオートが token0 なら逆数。アルトの桁が 12 多ければ 10^12 倍
    assert PoolInfo("0x0", True, 3000, 1e12, 6).price(sp) == pytest.approx(0.25e12)


# ---- Grafana 用の数字 (tbf/wickladder/metrics.py) ----


def _metric(text: str, name: str, **labels) -> float:
    want = {f'{k}="{v}"' for k, v in labels.items()}
    for line in text.splitlines():
        if line.startswith(name + "{") or line.startswith(name + " "):
            lab = line[len(name):].split("}")[0].lstrip("{")
            if want <= set(lab.split(",")):
                return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"{name} {labels} が無い")


def test_metrics_show_orders_and_totals_that_survive_restart(tmp_path):
    from tbf.wickladder.__main__ import Fleet
    from tbf.wickladder.metrics import Stats, render

    path = tmp_path / "w.toml"
    path.write_text(CFG)
    cfg = load_config(path)
    csv_path = str(tmp_path / "r.csv")

    def start() -> Fleet:
        fleet = Fleet(csv_path, Stats.load(csv_path))
        r = _runner(tmp_path, cfg.pairs[0])
        r.stats = fleet.stats
        fleet.runners, fleet.cfg = {"P": r}, cfg
        return fleet

    fleet = start()
    r = fleet.runners["P"]
    lad = r.ladders["P/a"]  # 距離 2%、幅 2% (既定)
    lad.sim.on_ref(0, 100.0)
    lad.sim.on_thin(20, 100.0)
    r._record_placements(lad, 20)
    text = render(fleet, fleet.stats, now=lambda: 1000.0)
    assert _metric(text, "wickladder_up") == 1
    assert _metric(text, "wickladder_ladder_order_price", ladder="P/a", side="buy", edge="near") == pytest.approx(98.0)
    assert _metric(text, "wickladder_ladder_order_price", ladder="P/a", side="sell", edge="far") == pytest.approx(104.0)
    assert _metric(text, "wickladder_ladder_holding", ladder="P/a") == 0
    assert _metric(text, "wickladder_ladder_placements_total", ladder="P/a") == 1

    # 買いに触れて回収待ち → 注文の端は消え、holding が 1
    lad.sim.on_thin(30, 95.0, block=3)
    text = render(fleet, fleet.stats)
    assert _metric(text, "wickladder_ladder_holding", ladder="P/a") == 1
    assert 'wickladder_ladder_order_price{ladder="P/a"' not in text
    lad.sim.on_time(1000)
    r._flush()
    text = render(fleet, fleet.stats)
    (row,) = read_csv(csv_path)
    assert _metric(text, "wickladder_ladder_touches_total", ladder="P/a", side="buy", outcome="filled") == 1
    assert _metric(text, "wickladder_ladder_touches_total", ladder="P/a", side="sell", outcome="bounced") == 0
    assert _metric(text, "wickladder_ladder_pnl_quote", ladder="P/a") == pytest.approx(float(row["pnl_quote"]))
    assert _metric(text, "wickladder_ladder_last_touch_timestamp_seconds", ladder="P/a") == 30

    # 再起動しても、累計は CSV から続きになる
    text = render(start(), Stats.load(csv_path))
    assert _metric(text, "wickladder_ladder_touches_total", ladder="P/a", side="buy", outcome="filled") == 1
    assert _metric(text, "wickladder_ladder_placements_total", ladder="P/a") == 1
    assert _metric(text, "wickladder_ladder_pnl_quote", ladder="P/a") == pytest.approx(float(row["pnl_quote"]))


def test_config_command_checks_without_network(tmp_path):
    import asyncio

    from tbf.wickladder.__main__ import main

    good = tmp_path / "w.toml"
    good.write_text(CFG)
    assert asyncio.run(main(["config", "--config", str(good)])) == 0
    bad = tmp_path / "bad.toml"
    bad.write_text("[params]\noffset_pct = 2\n")
    with pytest.raises(SystemExit):
        asyncio.run(main(["config", "--config", str(bad)]))


def test_dashboard_uses_only_metrics_that_exist():
    """ダッシュボードの wickladder の行とアラートが、/metrics に無い名前を見ていないこと"""
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    d = json.loads((root / "deploy/monitoring/grafana/dashboards/trade-bots-research.json").read_text())
    row = next(p for p in d["panels"] if p["type"] == "row" and "wickladder" in p["title"])
    below = [p for p in d["panels"] if p["gridPos"]["y"] > row["gridPos"]["y"]]
    end = min((p["gridPos"]["y"] for p in below if p["type"] == "row"), default=float("inf"))
    exprs = [t["expr"] for p in below if p["gridPos"]["y"] < end for t in p["targets"]]
    exprs.append((root / "deploy/monitoring/prometheus/alerts.yml").read_text())
    names = {n for e in exprs for n in re.findall(r"wickladder_[a-z0-9_]+", e)}
    src = (root / "tbf/wickladder/metrics.py").read_text()
    assert len(names) > 5 and all(f'"{n}"' in src for n in names), names
