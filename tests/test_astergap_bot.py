"""Operational checks for the paper-only three-distance runner."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tbf.astergap.__main__ import dispatch, resume
from tbf.astergap.bot import (
    LEGACY,
    GAPS_BP,
    NO_DATA_MS,
    Monitor,
    inspect_case,
    plans,
    report,
    serve,
)
from tbf.astergap.hyperliquid import HyperliquidEngine
from tbf.astergap.markets import Rules
from tbf.astergap.paper import AsterEngine
from tbf.pdxgap.market import MarketInfo
from tbf.pdxgap.state import StateStore

SYMBOL = "AKEUSDT"
RULES = {SYMBOL: Rules(MarketInfo(SYMBOL, SYMBOL, 1.0, 0.1, 1.0, 5.0, 1.0), 1, 500, 0.85, 1.15, 1, 500, 5)}
CONFIG = Path(__file__).resolve().parents[1] / "gap-aster.toml"


def quote(engines, t):
    for v in (engines[0].maker_venue, "binance"):
        dispatch(
            engines,
            v,
            {"e": "depthUpdate", "s": SYMBOL, "E": t, "u": t, "b": [[99, 40]], "a": [[101, 40]]},
            t,
        )
        dispatch(
            engines, v, {"e": "markPriceUpdate", "s": SYMBOL, "E": t, "p": 100, "T": 3600000, "r": 0}, t
        )
    dispatch(engines, "binance", {"e": "aggTrade", "s": SYMBOL, "E": t, "T": t, "p": 100, "a": t}, t)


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
        engines,
        "aster",
        {"e": "aggTrade", "s": SYMBOL, "E": 5600, "T": 5600, "a": 1, "m": True, "p": "94.4", "q": 500},
        5600,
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
        store.append_episode(
            {"id": id_, "closed_at": end, "entry_usd": 200, "pnl": pnl, "pnl_excluded": excluded}
        )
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
        assert f'astergap_ready_markets{{gap_bp="{bp}",mode="paper",bot="gap-aster"}} 1' in rendered
    for e in engines:
        e.disconnect(5000)
    for e in engines:
        e.advance(NO_DATA_MS + 4899)
    mon(engines)
    for e in engines:
        e.advance(NO_DATA_MS + 4900)
    with pytest.raises(RuntimeError, match="10分"):
        mon(engines)


@pytest.mark.parametrize("venue,bot,engine_type", [
    ("aster", "gap-aster", AsterEngine),
    ("hyperliquid", "gap-hyperliquid", HyperliquidEngine),
])
def test_gap_distances_only_use_fresh_primary_entries(tmp_path, monkeypatch, venue, bot, engine_type):
    cases = plans(CONFIG.with_name(bot + ".toml"), tmp_path, venue)
    engines = [engine_type(replace(cfg, markets=(SYMBOL,)), RULES, 0) for cfg, _ in cases]
    monitor = Monitor(venue)
    monitor.prepare(list(reversed(engines)))
    for e in engines:
        e.on_trades_up([SYMBOL], 0)
    quote(engines, 4900)
    for e in engines:
        e.advance(5600)
    monitor(engines)
    monkeypatch.setattr("tbf.astergap.bot.now_ms", lambda: 5600)
    text = monitor.metrics()
    labels = f'mode="paper",bot="{bot}"'
    assert text.count("\ngap_paper_order_distance_bps{") == 2
    assert f'gap_paper_order_distance_bps{{{labels},symbol="AKE",side="buy"}} 421.05' in text
    assert f'gap_paper_order_distance_bps{{{labels},symbol="AKE",side="sell"}} 396.04' in text
    assert f'gap_paper_orders{{{labels}}} 2' in text
    assert f'gap_paper_ready_markets{{{labels}}} 1' in text
    # 入口が残っていても Binance の板が古ければ、距離を 0 として流さない。
    monkeypatch.setattr("tbf.astergap.bot.now_ms", lambda: 7000)
    stale = monitor.metrics()
    assert f'gap_paper_orders{{{labels}}} 2' in stale
    assert f'gap_paper_ready_markets{{{labels}}} 0' in stale
    assert "gap_paper_order_distance_bps{" not in stale


def test_service_uses_same_paper_runner():
    for unit in ("user/astergap-paper", "services/gap-aster"):
        text = (CONFIG.parent / "deploy" / f"{unit}.service").read_text()
        assert "-m tbf.astergap.bot run " in text
        assert "Restart=on-failure" in text and "--seconds" not in text
        assert "--metrics-port 8797" in text


@pytest.mark.parametrize(
    "venue,bot,engine_type",
    [
        ("aster", "gap-aster", AsterEngine),
        ("hyperliquid", "gap-hyperliquid", HyperliquidEngine),
    ],
)
def test_one_account_per_venue_and_excluded_or_stale_positions(
    tmp_path, monkeypatch, venue, bot, engine_type
):
    cases = plans(CONFIG.with_name(bot + ".toml"), tmp_path, venue)
    engines = [engine_type(replace(c, markets=(SYMBOL,)), RULES, 0) for c, _ in cases]
    mon = Monitor(venue)
    mon.prepare(list(reversed(engines)))  # pick by cap and gap, not list position
    for e, (_, folder) in zip(engines, cases):
        resume(e, StateStore(folder / "state.json"))
        e.on_trades_up([SYMBOL], 0)
    quote(engines, 4900)
    dispatch(
        engines,
        venue,
        {"e": "aggTrade", "s": SYMBOL, "E": 5600, "T": 5600, "a": 1, "m": True, "p": "93", "q": 500},
        5600,
    )
    for e in engines:
        e.advance(6600)
    assert all(e.episodes[SYMBOL].bn_pos == -10 for e in engines)
    assert engines[0].account and all(e.account is None for e in engines[1:])
    mon(engines)
    monkeypatch.setattr("tbf.astergap.bot.now_ms", lambda: 6600)
    text = mon.metrics()
    labels = f'{{mode="paper",bot="{bot}"}}'
    assert text.count("\ntbf_bot_equity_usd{") == 1 and text.count("\ntbf_bot_position_qty{") == 1
    assert f"tbf_bot_capital_usd{labels} 1000.0" in text
    assert f"tbf_bot_running{labels} 1" in text
    assert text.count("\ngap_paper_position_qty{") == 2 and 'mode="live"' not in text
    assert text.count(f"\n{LEGACY[venue]}_orders{{") == len(engines)
    primary = engines[0]
    pnl = primary.unrealized(primary.episodes[SYMBOL])
    assert f"tbf_bot_equity_usd{labels} {1000 + pnl}" in text
    cfg, folder = cases[0]
    row = inspect_case(cfg, folder, 6600, 0, venue)
    assert row["venue"] == venue and row["positions"][0][venue] == 10
    assert row["return_pct"] == pytest.approx(pnl / 10)
    assert row["equity_usd"] == pytest.approx(1000 + pnl)
    assert row["capital_usd"] == 1000
    for c, f in cases[1:]:
        assert inspect_case(c, f, 6600, 0, venue)["capital_usd"] is None
    # The Binance snapshot is more than 2 seconds old even before the next grid.
    monkeypatch.setattr("tbf.astergap.bot.now_ms", lambda: 7000)
    assert "tbf_bot_equity_usd" not in mon.metrics()
    quote(engines, 7200)
    primary.episodes[SYMBOL].flag("feed_gap")
    primary._commit()
    monkeypatch.setattr("tbf.astergap.bot.now_ms", lambda: 7300)
    # A position the closing record will exclude must not blank the whole account.
    text = mon.metrics()
    assert f"gap_paper_equity_available{labels} 1" in text and f"gap_paper_left_out{labels} 1" in text
    assert f"tbf_bot_equity_usd{labels} 1000" in text
    row = inspect_case(cfg, folder, 7300, 0, venue)
    assert row["open_mark"] is not None and row["equity_usd"] == 1000


def test_legacy_aster_results_survive_promotion_and_drawdown_survives_restart(tmp_path):
    cfg, folder = plans(CONFIG, tmp_path)[0]
    store = StateStore(folder / "state.json")
    old = AsterEngine(cfg, RULES, 1)
    save = resume(old, store)
    old.totals.pnl = 25
    old.totals.episodes = 1
    save()
    store.append_episode(
        {"id": "legacy", "closed_at": 12, "pnl": 25, "entry_usd": 500, "pnl_excluded": False}
    )
    assert "paper_account" not in store.load()
    e = AsterEngine(cfg, RULES, 1000)
    Monitor().prepare([e])
    resume(e, store)
    assert e.account.capital == 1000 and e.account.peak == e.account.equity == 1025
    e.totals.pnl -= 30
    e.totals.episodes += 1
    store.append_episode(
        {"id": "new", "closed_at": 1000, "pnl": -30, "entry_usd": 500, "pnl_excluded": False}
    )
    e._commit()
    again = AsterEngine(cfg, RULES, 2000)
    Monitor().prepare([again])
    resume(again, store)
    assert again.account.equity == 995 and again.account.peak == 1025
    assert again.account.max_dd == pytest.approx(30 / 1025)
    assert again.account.started_ms == 1000
    row = inspect_case(cfg, folder, 2000, 0)
    assert row["realized"] == -5 and row["closed"] == 2 and row["return_pct"] == pytest.approx(-0.5)
    assert inspect_case(cfg, folder, 150000, 0)["equity_usd"] is None
    with pytest.raises(ValueError):
        inspect_case(cfg, folder, 2000, 0, "hyperliquid")
    with pytest.raises(ValueError, match="continuous bot"):
        resume(AsterEngine(cfg, RULES, 2000), store)
    with pytest.raises(ValueError, match="different strategy"):
        resume(HyperliquidEngine(cfg, RULES, 2000), store)


def test_hlgap_separate_paper_service_and_plans(tmp_path):
    cases = plans(CONFIG.with_name("gap-hyperliquid.toml"), tmp_path, "hyperliquid")
    assert len(cases) == 1
    cfg, folder = cases[0]
    assert cfg.mode == "paper" and len(cfg.markets) == 10 and cfg.order_usd == 1000
    assert cfg.gap_pct == 0.05 and cfg.fees.pdx_maker == 0.00015
    assert folder.name == "1000usd-500bp"
    for unit in ("user/hlgap-paper", "services/gap-hyperliquid"):
        text = (CONFIG.parent / "deploy" / f"{unit}.service").read_text()
        assert "config --venue hyperliquid" in text and "run --venue hyperliquid" in text
        assert "--metrics-port 8798" in text and "--seconds" not in text
        assert "hlgap-paper" in text and "astergap-paper" not in text
    with pytest.raises(ValueError, match="mismatch"):
        Monitor().prepare([HyperliquidEngine(cfg, RULES, 1000)])
    with pytest.raises(ValueError, match="one primary"):
        Monitor().prepare([AsterEngine(replace(cfg, gap_pct=0.055), RULES, 0)])


@pytest.mark.asyncio
async def test_hlgap_runner_uses_hyperliquid_stream_and_metadata(tmp_path, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr("tbf.astergap.bot.run", run)
    cases = plans(CONFIG.with_name("gap-hyperliquid.toml"), tmp_path, "hyperliquid")
    await serve(cases, 0, "hyperliquid")
    assert run.await_args.args[2] is None
    assert run.await_args.kwargs["venue"] == "hyperliquid"
    assert run.await_args.kwargs["monitor"].venue == "hyperliquid"
