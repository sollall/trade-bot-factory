import json
import math
from datetime import datetime, timezone

import pytest

from tbf import Bot, Fees, Risk
from tbf.backtest.__main__ import main as backtest_main
from tbf.backtest.engine import backtest_async
from tbf.backtest.sweep import configure, parse_grid, score
from tbf.backtest.walkforward import DAY, chain, make_folds, walk_forward
from tbf.core.types import HOUR, Candle, FundingPoint

import sample_bots

T0 = 1_767_225_600_000  # 2026-01-01
FREE = Fees(0, 0)


def daily(closes):
    return [Candle(T0 + i * DAY, closes[i - 1] if i else c, c, c, c) for i, c in enumerate(closes)]


def long_or_flat(**kw):
    """params.side == 1 ならロング、0 ならノーポジ"""
    base = dict(
        id="lf", symbol="X", timeframe="1d", lookback=1, capital=1000, fees=FREE,
        risk=Risk(max_drawdown=None), params={"side": 0}, strategy=lambda ctx: ctx.params["side"],
    )
    return Bot(**{**base, **kw})


def test_make_folds():
    folds = make_folds(0, 100, 50, 20)
    assert folds == [(0, 50, 50, 70), (20, 70, 70, 90)]
    assert make_folds(0, 60, 50, 20) == []


def test_parse_grid_and_configure():
    combos = parse_grid(["a=1,2", "leverage=2,3"])
    assert combos == [{"a": 1, "leverage": 2}, {"a": 1, "leverage": 3}, {"a": 2, "leverage": 2}, {"a": 2, "leverage": 3}]
    b = configure(long_or_flat(), {"side": 1, "leverage": 2})
    assert b.params["side"] == 1 and b.leverage == 2.0
    assert parse_grid([]) == [{}]


async def test_trade_window_uses_history_but_trades_only_inside():
    seen = []

    def strat(ctx):
        seen.append(len(ctx.closes))
        return 1

    bot = long_or_flat(lookback=5, strategy=strat)
    bars = daily([100 + i for i in range(30)])
    r = await backtest_async(bot, {"X": bars}, trade_from=T0 + 10 * DAY, trade_until=T0 + 20 * DAY)
    assert r.equity[0].time == T0 + 10 * DAY and r.equity[-1].time == T0 + 20 * DAY
    assert all(f.time >= T0 + 11 * DAY for f in r.fills)  # 最初の判断は窓の 1 本目の確定後
    assert seen[0] == 5  # 窓より前の足が lookback ぶん渡されている
    assert r.bars_total == 10


async def test_chain_compounds_folds():
    bot = long_or_flat(params={"side": 1})
    a = await backtest_async(bot, {"X": daily([100, 100, 110, 110])})  # +10%
    b = await backtest_async(bot, {"X": daily([200, 200, 220, 220])})  # +10%
    c = chain(bot, [a, b])
    assert c.metrics.total_return == pytest.approx(0.21)
    assert c.equity[0].equity == 1000 and len(c.fills) == 2


async def test_walk_forward_picks_what_worked_in_training():
    # 前半 120 日は上昇、後半 120 日は下落
    closes = [100 * 1.015**i for i in range(120)] + [100 * 1.015**119 * 0.99**i for i in range(1, 121)]
    bars = {"X": daily(closes)}
    combos = parse_grid(["side=0,1"])
    res = await walk_forward(long_or_flat(), bars, {}, combos, train_days=60, test_days=30, objective="return")
    chosen = [f.chosen["side"] for f in res.folds]
    # 学習期間が上昇ならロング、下落ならノーポジを選ぶ
    assert chosen[0] == 1 and chosen[-1] == 0
    # 相場が変わった直後の窓では、学習期間に合わせた設定が外れて損をする
    assert any(f.test.metrics.total_return < 0 for f in res.folds)
    assert sum(res.choices.values()) == len(res.folds)
    # 全期間で見た最良はロング (上げ幅の方が大きいので)
    assert res.in_sample_combo == {"side": 1}


async def test_walk_forward_errors():
    bars = {"X": daily([100] * 50)}
    with pytest.raises(ValueError, match="2 つ以上"):
        await walk_forward(long_or_flat(), bars, {}, [{"side": 1}], 30, 10)
    with pytest.raises(ValueError, match="短すぎ"):
        await walk_forward(long_or_flat(), bars, {}, parse_grid(["side=0,1"]), 40, 20)


def test_score_objectives():
    from tbf.backtest.engine import BacktestResult
    from tbf.core.metrics import compute_metrics
    from tbf.core.portfolio import Portfolio
    from tbf.core.types import EquityPoint

    eq = [EquityPoint(0, 100), EquityPoint(DAY, 90), EquityPoint(2 * DAY, 120)]
    r = BacktestResult("x", compute_metrics(eq, []), eq, [], None, Portfolio())
    assert score(r, "return") == pytest.approx(0.2)
    assert score(r, "calmar") == pytest.approx(r.apr / 0.1)
    assert math.isfinite(score(r, "sharpe"))
    empty = BacktestResult("x", compute_metrics([], []), [], [], None, Portfolio())
    assert score(empty, "sharpe") == -math.inf


async def test_cli_walk_forward_from_cache(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("tbf.backtest.__main__.load_all", lambda: [sample_bots.carry])
    days = 200
    end = T0 + days * 24 * HOUR
    # 4 時間足ではなく bot の足 (1h) でキャッシュを置く
    hours = days * 24
    candles = [[T0 + i * HOUR, 3000, 3001, 2999, 3000, 1] for i in range(hours)]
    rates = [0.00003 if (i // (24 * 40)) % 2 == 0 else -0.00001 for i in range(hours)]
    funding = [[T0 + (i + 1) * HOUR, r, 0.0] for i, r in enumerate(rates)]
    (tmp_path / f"binance_spot_ETHUSDT_1h_{T0}_{end}.json").write_text(json.dumps({"candles": candles, "funding": []}))
    (tmp_path / f"hyperliquid_perp_ETH_1h_{T0}_{end}.json").write_text(json.dumps({"candles": candles, "funding": funding}))
    to = datetime.fromtimestamp(end / 1000, tz=timezone.utc).replace(tzinfo=None).isoformat()
    code = await backtest_main(
        ["--bot", "sample_carry", "--from", "2026-01-01", "--to", to, "--cache", str(tmp_path),
         "--out", str(tmp_path / "out"), "--sweep", "entry_apr=5,20", "--walk-forward", "60:30"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "ウォークフォワード: 学習 60 日 / 検証 30 日" in out and "検証期間をつないだ成績 (OOS)" in out
    report = json.loads((tmp_path / "out" / "sample_carry.walkforward.json").read_text())
    assert len(report["folds"]) == 4 and report["oos"]["funding_income"] != 0
    assert "ウォークフォワード" in (tmp_path / "out" / "sample_carry.walkforward.html").read_text()


async def test_cli_rejects_walk_forward_without_sweep():
    with pytest.raises(SystemExit):
        await backtest_main(["--bot", "btc_vol_breakout", "--walk-forward", "60:30"])


# --- chain() は各期間の開始資産で割ってからつなぐ (候補の capital が bot と違っても成績が変わらない) ---


async def test_chain_normalizes_each_fold_by_its_start_equity():
    up = daily([100, 100, 110, 110])  # +10%
    a = await backtest_async(long_or_flat(capital=500, params={"side": 1}), {"X": up})
    b = await backtest_async(long_or_flat(capital=2000, params={"side": 1}), {"X": up})
    for parts in ([a, b], [b, a]):
        c = chain(long_or_flat(), parts)
        assert c.equity[0].equity == 1000
        assert c.metrics.total_return == pytest.approx(0.21)


async def test_chain_flat_folds_with_different_capital_stay_flat():
    flat = daily([100, 101, 99, 100])
    parts = [await backtest_async(long_or_flat(capital=cap), {"X": flat}) for cap in (500, 2000, 1000, 7000)]
    c = chain(long_or_flat(), parts)
    assert all(p.equity == pytest.approx(1000) for p in c.equity)
    assert c.metrics.max_drawdown == pytest.approx(0)


async def test_chain_fees_do_not_depend_on_fold_capital():
    fees = Fees(0.001, 5)
    a_bars, b_bars = daily([100, 100, 110, 105]), daily([200, 200, 190, 220])

    def run(cap, bars):
        return backtest_async(long_or_flat(capital=cap, fees=fees, params={"side": 1}), {"X": bars})

    mixed = chain(long_or_flat(fees=fees), [await run(500, a_bars), await run(2000, b_bars)])
    same = chain(long_or_flat(fees=fees), [await run(1000, a_bars), await run(1000, b_bars)])
    assert mixed.fees > 0
    assert mixed.fees == pytest.approx(same.fees)
    assert mixed.equity[-1].equity == pytest.approx(same.equity[-1].equity)


async def test_walk_forward_capital_candidates_match_same_capital():
    closes = [100 * 1.015**i for i in range(120)] + [100 * 1.015**119 * 0.99**i for i in range(1, 121)]
    bars = {"X": daily(closes)}
    bot = long_or_flat(fees=Fees(0.001, 5), params={"side": 1})
    base = await walk_forward(bot, bars, {}, [{"side": 1}, {"side": 1}], 60, 30, objective="return")
    for combos in (parse_grid(["capital=500,2000"]), parse_grid(["capital=2000,500"])):
        res = await walk_forward(bot, bars, {}, combos, 60, 30, objective="return")
        assert res.oos.equity[0].equity == 1000
        assert res.oos.metrics.total_return == pytest.approx(base.oos.metrics.total_return)
        assert [p.equity for p in res.oos.equity] == pytest.approx([p.equity for p in base.oos.equity])
        assert res.oos.fees == pytest.approx(base.oos.fees)


async def test_chain_carry_compounds_fold_multipliers():
    hours = 200
    bars = [Candle(T0 + i * HOUR, 3000, 3001, 2999, 3000 + (i % 7) - 3) for i in range(hours)]
    rates = [0.00003 if (i // 50) % 2 == 0 else -0.00001 for i in range(hours)]
    funding = {"perp": [FundingPoint(T0 + (i + 1) * HOUR, r, 0.0) for i, r in enumerate(rates)]}
    data = {"spot": bars, "perp": bars}
    bot = sample_bots.carry.with_params(lookback_hours=8, entry_apr=5, exit_apr=0, min_hold_hours=4)
    windows = [(T0 + 24 * HOUR, T0 + 112 * HOUR), (T0 + 112 * HOUR, T0 + 200 * HOUR)]
    parts = [
        await backtest_async(configure(bot, {"capital": cap}), data, funding, trade_from=s, trade_until=e)
        for cap, (s, e) in zip((500, 5000), windows)
    ]
    assert [p.equity[0].equity for p in parts] == [500, 5000]
    assert all(p.funding_income != 0 and p.transfer_costs > 0 for p in parts)
    mult = [p.equity[-1].equity / p.equity[0].equity for p in parts]
    c = chain(bot, parts)
    assert c.equity[0].equity == bot.capital
    assert c.equity[-1].equity == pytest.approx(bot.capital * mult[0] * mult[1])
    k = [bot.capital / 500, bot.capital * mult[0] / 5000]
    assert c.funding_income == pytest.approx(parts[0].funding_income * k[0] + parts[1].funding_income * k[1])
    assert c.transfer_costs == pytest.approx(parts[0].transfer_costs * k[0] + parts[1].transfer_costs * k[1])


def test_chain_rejects_non_positive_start_equity():
    from tbf.backtest.engine import BacktestResult
    from tbf.core.metrics import compute_metrics
    from tbf.core.portfolio import Portfolio
    from tbf.core.types import EquityPoint

    eq = [EquityPoint(0, 0.0), EquityPoint(DAY, 10.0)]
    bad = BacktestResult("x", compute_metrics(eq, []), eq, [], None, Portfolio())
    with pytest.raises(ValueError, match="開始資産"):
        chain(long_or_flat(), [bad])
