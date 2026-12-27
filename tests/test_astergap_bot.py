"""Operational checks for the paper-only three-distance runner."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tbf.astergap.__main__ import dispatch, resume
from tbf.astergap.bot import (
    GAPS_BP,
    NO_DATA_MS,
    Monitor,
    inspect_case,
    plans,
    report,
    serve,
)
from tbf.astergap.markets import Rules
from tbf.astergap.paper import AsterEngine
from tbf.pdxgap.market import MarketInfo
from tbf.pdxgap.state import StateStore

SYMBOL = "AKEUSDT"
RULES = {SYMBOL: Rules(MarketInfo(SYMBOL, SYMBOL, 1.0, 0.1, 1.0, 5.0, 1.0), 1, 500, 0.85, 1.15, 1, 500, 5)}
CONFIG = Path(__file__).resolve().parents[1] / "astergap.toml"


def quote(engines, t):
    for v in ("aster", "binance"):
        dispatch(engines, v, dict(e="depthUpdate", s=SYMBOL, E=t, u=t, b=[[99, 40]], a=[[101, 40]]), t)
        dispatch(engines, v, dict(e="markPriceUpdate", s=SYMBOL, E=t, p=100, T=3600000, r=0), t)
    dispatch(engines, "binance", dict(e="aggTrade", s=SYMBOL, E=t, T=t, p=100, a=t), t)


def test_live_configuration_rejected_and_paper_plans(tmp_path):
    cases = plans(CONFIG, tmp_path)
    assert [cfg.gap_pct for cfg, _ in cases] == [0.05, 0.055, 0.06]
    assert all(len(cfg.markets) == 26 and cfg.order_usd == 1000 and cfg.mode == "paper" for cfg, _ in cases)
    assert len({p for _, p in cases}) == 3
    bad = tmp_path / "live.toml"
    bad.write_text(CONFIG.read_text().replace('mode = "paper"', 'mode = "live"'))
    with pytest.raises(ValueError, match="paper"):
        plans(bad, tmp_path)


@pytest.mark.asyncio
async def test_continuous_runner_has_no_timeout(tmp_path, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr("tbf.astergap.bot.run", run)
    cases = plans(CONFIG, tmp_path)
    await serve(cases, 0)
    assert run.await_args.args[2] is None
    assert run.await_args.kwargs["cases"] == cases


def test_same_trade_different_thresholds_then_restore(tmp_path):
    cases = plans(CONFIG, tmp_path)
    engines = []
    for cfg, folder in cases:
        e = AsterEngine(cfg, RULES, 0)
        resume(e, StateStore(folder / "state.json"))
        e.on_trades_up([SYMBOL], 0)
        engines.append(e)
    quote(engines, 4900)
    dispatch(
        engines, "aster", dict(e="aggTrade", s=SYMBOL, E=5600, T=5600, a=1, m=True, p="94.4", q=500), 5600
    )
    assert [len(e.episodes) for e in engines] == [1, 1, 0]
    assert [e.episodes[SYMBOL].entry_px for e in engines[:2]] == [95, 94.5]
    for e in engines:
        e.advance(6600)
    assert [e.episodes[SYMBOL].bn_pos for e in engines[:2]] == [-10, -10]
    cfg, folder = cases[0]
    row = inspect_case(cfg, folder, 6600, 0)
    assert row["open"] == 1 and row["open_mark"] == pytest.approx(39.4575)
    assert row["realized"] is None
    new = AsterEngine(cfg, RULES, 7000)
    resume(new, StateStore(folder / "state.json"))
    assert not new.broker.orders and "restarted" in new.episodes[SYMBOL].flags
    assert inspect_case(cfg, folder, 7000, 0)["started_utc"] == row["started_utc"]
    assert inspect_case(cfg, folder, 7000, 0)["open_mark"] is None
    assert inspect_case(cfg, folder, 180000, 0)["health"] == "更新停止"


def test_closed_excluded_and_horizon(tmp_path, capsys):
    cases = plans(CONFIG, tmp_path)
    cfg, folder = cases[0]
    store = StateStore(folder / "state.json")
    e = AsterEngine(cfg, RULES, 7_200_000)
    resume(e, store)
    for id_, end, pnl, excluded in [
        ("ok", 7200000, 4, False),
        ("exclude", 7200000, 80, True),
        ("old", 300000, -1, False),
    ]:
        store.append_episode(dict(id=id_, closed_at=end, entry_usd=200, pnl=pnl, pnl_excluded=excluded))
    summary = inspect_case(cfg, folder, 7200000, 1)
    assert summary["closed"] == 2 and summary["excluded"] == 1
    assert summary["realized"] == 4 and summary["net_pct"] == 2
    report(cases[:1], 0, True)
    assert json.loads(capsys.readouterr().out)[0]["realized"] == 3


def test_outage_watchdog_and_isolated_metrics(tmp_path):
    engines = [AsterEngine(cfg, RULES, 0) for cfg, _ in plans(CONFIG, tmp_path)]
    mon = Monitor()
    mon(engines)
    for e in engines:
        e.on_trades_up([SYMBOL], 0)
    quote(engines, 4900)
    mon(engines)
    rendered = mon.metrics()
    for bp in GAPS_BP:
        assert f'astergap_ready_markets{{gap_bp="{bp}",mode="paper"}} 1' in rendered
    for e in engines:
        e.disconnect(5000)
    for e in engines:
        e.advance(NO_DATA_MS + 4899)
    mon(engines)
    for e in engines:
        e.advance(NO_DATA_MS + 4900)
    with pytest.raises(RuntimeError, match="10分"):
        mon(engines)


def test_service_uses_same_paper_runner():
    for location in ("user", "services"):
        text = (CONFIG.parent / "deploy" / location / "astergap-paper.service").read_text()
        assert "-m tbf.astergap.bot run " in text
        assert "Restart=on-failure" in text and "--seconds" not in text
        assert "--metrics-port 8797" in text
