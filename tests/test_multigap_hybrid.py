import json
import struct
from dataclasses import replace
from pathlib import Path

import pytest

from tbf.multigap import hybrid, paradex
from tbf.multigap.feeds import Market, Trade
from tbf.multigap.feeds import Quote
from tbf.multigap.portfolio import Ledger, Portfolio, Settings

CFG = Settings.read(Path(__file__).parents[1] / "multigap-hybrid.toml")
SYM = "STRKUSDT"
DEX = Market("paradex", "STRK-USD-PERP", SYM)
BN = Market("binance", SYM, SYM)
ALT = Market("edgex", "23", SYM)


def account(**kw):
    return Portfolio(replace(CFG, **kw), Ledger(":memory:"), {DEX: .1})


def book(bot, m, now, bid, ask, qty=20):
    bot.book(m, Quote(now, now, bid, ask, qty, qty))


def event(bot, kind):
    return json.loads(bot.ledger.db.execute(
        "SELECT data FROM hybrid_log WHERE kind=?", (kind,)).fetchone()[0])


@pytest.mark.parametrize("side", [1, -1])
def test_taker_checks_again_hedges_best_other_and_closes(side):
    bot = account()
    book(bot, DEX, 1000, *( (98.9, 99) if side > 0 else (101, 101.1) ), qty=5)
    book(bot, BN, 1000, 99.99, 100.01, qty=4)
    bot.step(1000)
    assert bot.pending[SYM][1].hedge == BN
    bot.step(1099)
    assert not bot.positions
    bot.step(1100)
    p = bot.positions[SYM]
    assert (p.mode, p.side, p.qty, p.hedge) == ("taker", side, 4, None)
    book(bot, ALT, 1199, *( (100.3, 100.4) if side > 0 else (99.6, 99.7) ))
    bot.step(1199)
    assert not p.hedge
    bot.step(1200)
    assert p.hedge == ALT
    assert p.price == pytest.approx((100-side)*(1+side*.0001))
    assert p.hedge_px == pytest.approx((100+side*.3)*(1-side*.0001))
    book(bot, DEX, 1300, 99.99, 100.01, qty=3)
    book(bot, ALT, 1300, 99.99, 100.01)
    bot.step(1300)
    assert bot.positions
    book(bot, DEX, 1301, 99.99, 100.01)
    bot.step(1301)
    x = event(bot, "close")
    px = (100-side*.01)*(1-side*.0001)
    hx = (100+side*.01)*(1+side*.0001)
    gross = 4*side*(px-p.price+p.hedge_px-hx)
    assert x["net"] == pytest.approx(gross-4*.00045*(px+p.price+p.hedge_px+hx))
    assert not bot.positions and not bot.allowed(SYM, 1350)


def test_cancel_vanished_or_disconnected_signal():
    bot = account()
    book(bot, DEX, 1000, 98, 99)
    book(bot, BN, 1000, 100, 101)
    bot.step(1000)
    book(bot, BN, 1080, 99, 100)
    bot.step(1100)
    assert not bot.positions and bot.counts["expired"] == 1
    book(bot, BN, 1200, 100, 101)
    bot.step(1200)
    bot.reset(BN)
    assert not bot.pending and bot.counts["interrupted"] == 1


def test_reject_cost_depth_unit_mismatch_stale_skew_and_cross():
    bot = account(gap_bp=20)
    book(bot, DEX, 1000, 99, 100)
    book(bot, BN, 1000, 100.30, 101)
    assert not bot.route(SYM, 1000)  # 30 - 19 - 4 < 10
    book(bot, BN, 1100, 101, 102, .01)
    book(bot, Market("nado", "42", "ETHUSDT"), 1100, 110, 111)
    assert not bot.route(SYM, 1100)
    book(bot, BN, 2100, 101, 102)
    assert not bot.route(SYM, 2100)
    book(bot, DEX, 2100, 99, 100)
    assert bot.route(SYM, 2100) and not bot.route(SYM, 4601)
    book(bot, BN, 2101, 102, 101)
    assert not bot.route(SYM, 2101)


def test_hedge_disappears_forced_exit_after_restart(tmp_path):
    path = tmp_path / "test.sqlite"
    bot = Portfolio(CFG, Ledger(path), {})
    book(bot, DEX, 1000, 98, 99)
    book(bot, BN, 1000, 100, 101)
    bot.step(1000)
    bot.step(1100)
    bot.reset(BN)
    assert not bot.allowed("ETHUSDT", 1111)
    bot = Portfolio(CFG, Ledger(path), {})
    bot.step(4100)
    assert bot.positions[SYM].late
    book(bot, DEX, 4200, 95, 96)
    bot.step(4200)
    x = event(bot, "flatten")
    assert x["net"] < x["gross"] < 0 and not x["hedge"]
    bot = Portfolio(CFG, Ledger(path), {})
    assert not bot.positions and not bot.allowed(SYM, 4300)
    with pytest.raises(ValueError):
        Portfolio(replace(CFG, gap_bp=100), Ledger(path), {})


def test_maker_through_only_in_order_window_and_instrument():
    bot = account(taker_enabled=False)
    book(bot, BN, 1000, 100.01, 100.09)
    book(bot, DEX, 1000, 100, 100.1)
    bot.step(1000)
    bot.trade(Trade(DEX, 1499, 94, 2, False, "early"), 1500)
    assert not bot.positions
    order = bot.orders[DEX][-1]
    assert (order.buy, order.sell) == (95, 105.1)
    bot.trade(Trade(ALT, 1501, 94, 2, False, "other"), 1501)
    bot.trade(Trade(DEX, 1501, 95, 2, False, "touch"), 1501)
    bot.trade(Trade(DEX, 1501, 94, 2, True, "wrong"), 1501)
    assert not bot.positions
    bot.trade(Trade(DEX, 1501, 94, 2, False, "hit"), 1502)
    p = bot.positions[SYM]
    assert (p.mode, p.side, p.price, p.qty) == ("maker", 1, 95, 1)
    book(bot, BN, 1602, 92, 92.01)
    bot.step(1602)
    assert p.hedge == BN and p.hedge_px < p.price
    bot.step(1603)
    assert event(bot, "close")["fee"] == pytest.approx(
        95*.00005 + 100*.9999*.00045 + (92*.9999 + 92.01*1.0001)*.0005)


def test_maker_rejects_cross_during_activation_and_expired_quotes():
    bot = account(taker_enabled=False)
    book(bot, BN, 1000, 100, 101)
    book(bot, DEX, 1000, 100, 101)
    bot.step(1000)
    book(bot, DEX, 1350, 93, 94)
    bot.step(1500)
    assert bot.orders[DEX][-1].buy == 0
    bot.trade(Trade(DEX, 1600, 93, 1, False, "cross"), 1600)
    bot.trade(Trade(DEX, 6500, 110, 1, True, "expired"), 6500)
    assert not bot.positions


def test_unknown_maker_and_invalid_config(monkeypatch):
    monkeypatch.setattr(paradex, "discover", lambda refs: ({DEX.key: DEX}, []))
    monkeypatch.setattr(hybrid, "increments", lambda v: {DEX.key: .01})
    with pytest.raises(ValueError):
        hybrid.load_group("paradex", {}, {"BADUSDT": 50})
    assert hybrid.load_group("paradex", {}, {SYM: 50})[1] == {DEX: .01}
    for kw in (dict(maker={"binance": {SYM: 1}}), dict(min_usd=-1), dict(max_open=0),
               dict(hedge_latency_ms=3000), dict(maker={"edgex": {SYM: float("nan")}})):
        with pytest.raises(ValueError):
            replace(CFG, **kw)


def test_paradex_binary_snapshot_gap_and_regular_fills():
    name = bytes([len(DEX.key)]) + DEX.key.encode()
    books, trades = [], []
    dec = paradex.Decoder({DEX.key: DEX}, lambda *row: books.append(row), lambda m: None,
                          lambda t, now: trades.append(t))
    def depth(seq, delta):
        x = struct.pack("<HHHHqqB", 17, 3, 1, 3, 3000000, seq, delta)
        rows = b"".join(struct.pack("<HHqq", 16, 1, px*10**8, 2*10**8) for px in (99, 100))
        return x + rows + name
    dec.receive(depth(1, 0))
    assert books == [(DEX, 3000, 99, 2, 100, 2)]
    with pytest.raises(ValueError):
        dec.receive(depth(3, 1))
    for typ in (1, 2):
        x = struct.pack("<HHHHqqqBqqqB", 50, 1, 1, 3, 0, 9, 0, 2, 99*10**8, 10**8, 3000000, typ)
        dec.receive(x + name + b"\x02id")
    assert trades == [Trade(DEX, 3000, 99, 1, False, "id")]


def test_timeout_pair_report_and_hedged_restart(capsys):
    bot = account(max_hold_s=1)
    book(bot, DEX, 1000, 98, 99)
    book(bot, BN, 1000, 100, 101)
    bot.step(1000)
    bot.step(1100)
    bot.step(1200)
    bot = Portfolio(bot.cfg, bot.ledger, bot.ticks)
    assert bot.positions[SYM].hedge == BN
    bot.step(2100)
    assert bot.positions
    book(bot, DEX, 2300, 98, 99)
    book(bot, BN, 2300, 100, 101)
    bot.step(2300)
    assert event(bot, "close")["timeout"]
    bot.ledger.report(pairs=True)
    assert "taker STRKUSDT paradex binance 1 0 1" in capsys.readouterr().out


def test_race_maker_beats_pending_taker_and_prevents_duplicate():
    bot = account()
    book(bot, BN, 1000, 100, 100.1)
    book(bot, DEX, 1000, 100, 100.1)
    bot.step(1000)
    book(bot, DEX, 1550, 98, 99)
    bot.step(1550)
    assert bot.pending
    bot.trade(Trade(DEX, 1570, 94, 2, False, "fill"), 1570)
    assert not bot.pending
    bot.step(1650)
    assert bot.positions[SYM].mode == "maker"
    assert bot.counts["interrupted"] == 1
    assert bot.ledger.db.execute("SELECT count(*) FROM hybrid_log WHERE kind='entry'").fetchone()[0] == 1


def test_metrics_freshness_unhedged_and_realized_total():
    bot = account()
    rt = hybrid.Runtime(bot, {"paradex": {DEX.key: DEX}, "binance": {SYM: BN}})
    metrics = hybrid.Metrics(rt)
    book(bot, DEX, 1000, 98, 99)
    book(bot, BN, 1000, 100, 101)
    bot.step(1000)
    bot.step(1100)
    out = metrics.render(1100)
    assert 'multigap_books{venue="paradex",state="fresh"} 1' in out
    assert 'multigap_positions{state="unhedged"} 1' in out
    assert 'multigap_events_total{kind="entry"} 1' in out
    bot.reset(BN)
    book(bot, DEX, 4200, 98, 99)
    bot.step(4200)
    out = metrics.render(8000)
    assert 'multigap_books{venue="paradex",state="fresh"} 0' in out
    assert 'multigap_events_total{kind="flatten"} 1' in out
    assert 'multigap_positions{state="unhedged"} 0' in out
    assert 'multigap_net_usd -' in out
    assert out == metrics.render(8000) == hybrid.Metrics(rt).render(8000)


def test_service_has_no_credentials_and_uses_dedicated_paper_db():
    unit = (Path(__file__).parents[1] / "deploy/services/multigap-paper.service").read_text()
    assert "EnvironmentFile" not in unit
    assert "StateDirectory=trade-bot-multigap-paper" in unit
    assert "-m tbf.multigap.hybrid run " in unit
    assert "--db /var/lib/trade-bot-multigap-paper/hybrid.sqlite" in unit
    assert "--metrics-port " + unit.split("# tbf-metrics-port: ")[1].splitlines()[0] in unit
    assert "KillSignal=SIGINT" in unit


def test_shared_dashboard_dex_hedge_equity_and_restart():
    bot = account()
    rt = hybrid.Runtime(bot, {})
    metrics = hybrid.Metrics(rt)
    book(bot, DEX, 1000, 98, 99, qty=4)
    book(bot, ALT, 1000, 101, 102)
    bot.step(1000)
    bot.step(1100)
    rt.last_step = 1100
    out = metrics.render(1100)
    lab = 'mode="paper",bot="multigap"'
    assert f'tbf_bot_capital_usd{{{lab}}} 1000.0' in out
    assert 'route="成行 · paradex → 未ヘッジ"' in out
    assert 'leg="hedge"' not in out
    bot.step(1200)
    book(bot, DEX, 1300, 100.5, 101)
    book(bot, ALT, 1300, 100.6, 100.7)
    rt.last_step = 1300
    out = metrics.render(1300)
    assert 'route="成行 · paradex → edgex"' in out
    assert 'venue="paradex",leg="entry"} 4' in out
    assert 'venue="edgex",leg="hedge"} -4' in out
    assert 'basis="mark"' not in out
    assert 'basis="book"' in out
    p = bot.positions[SYM]
    expected = 4 * (100.5 - p.price + p.hedge_px - 100.7 - (p.price+p.hedge_px)*.00045)
    assert metrics.peak == pytest.approx(1000 + expected)
    assert f'tbf_bot_equity_usd{{{lab}}} {metrics.peak}' in out
    book(bot, DEX, 1500, 98, 99)
    metrics.sample(1500)
    assert metrics.max_dd > 0
    restarted = hybrid.Metrics(rt)
    assert (restarted.peak, restarted.max_dd) == (metrics.peak, metrics.max_dd)
    bot.reset(ALT)
    out = restarted.render(1600)
    assert f'gap_paper_equity_available{{{lab}}} 0' in out
    assert f'tbf_bot_equity_usd{{{lab}}}' not in out
    assert f'tbf_bot_position_unrealized_usd{{{lab}}}' not in out
    assert f'gap_paper_remaining_gap_ratio{{{lab}}}' not in out


def test_dashboard_history_bounded_totals_and_distances():
    from tbf.multigap.portfolio import Position

    bot = account(taker_enabled=False)
    rt = hybrid.Runtime(bot, {})
    for i in range(32):
        p = Position("maker" if i % 2 else "taker", DEX, 1, 2, 100, 1000 + i)
        bot.positions[SYM] = p
        bot.settle(p, 5000 + i, 101, 0, "flatten")
    metrics = hybrid.Metrics(rt)
    rt.last_step = 51000
    book(bot, DEX, 51000, 100, 101)
    book(bot, BN, 51000, 100, 101)
    bot.step(51000)
    bot.step(51500)
    out = metrics.render(51500)
    assert out.count('tbf_trade_closed_timestamp_seconds{') == 30
    assert 'opened_ms="1001"' not in out and 'opened_ms="1002"' in out
    assert 'route="指値 · paradex → 片側撤退"' in out
    assert 'route="成行 · paradex → 片側撤退"' in out
    for key in ("closed", "flatten"):
        for method in ("指値", "成行"):
            assert f'multigap_method_{key}{{mode="paper",bot="multigap",method="{method}"}} 16' in out
    assert sum(r["net"] for r in metrics.methods.values()) == pytest.approx(metrics.net)
    assert 'gap_paper_orders{mode="paper",bot="multigap"} 2' in out
    assert 'symbol="STRK @paradex",side="buy"} 526.32' in out
    assert 'symbol="STRK @paradex"' not in metrics.render(56500)
