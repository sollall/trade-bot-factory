"""Exercise the public WS adapter and paper engine with a deterministic clock."""

from dataclasses import replace
from pathlib import Path

import pytest

from tbf.astergap.__main__ import report, resume, streams
from tbf.astergap.markets import Rules, load_config, rules_for
from tbf.astergap.paper import AsterEngine
from tbf.pdxgap.config import Config
from tbf.pdxgap.market import BUY, MarketInfo
from tbf.pdxgap.state import StateStore, read_jsonl

S = "AKEUSDT"
RULES = {S: Rules(MarketInfo(S, S, 1, 0.1, 1, 5, 1), 1, 500, 0.85, 1.15, 1, 500, 5)}
CFG = Config(order_usd=1000, markets=(S,), exclude=())


def send(e, t, v, event, **values):
    e.frame(v, dict(e=event, s=S, E=t, **values), t)


def depth(e, t, v="binance", qty=10, seq=None, bid=99, ask=101):
    send(e, t, v, "depthUpdate", u=seq or t, b=[[bid, qty], [bid - 1, qty]], a=[[ask, qty], [ask + 1, qty]])


def quotes(e, t, qty=10, aster_mark=100, due=8000):
    for v in ("binance", "aster"):
        depth(e, t, v, qty)
        send(
            e,
            t,
            v,
            "markPriceUpdate",
            p=100 if v == "binance" else aster_mark,
            r="0.001" if v == "binance" else "0.002",
            T=due,
        )
    send(e, t, "binance", "aggTrade", T=t, a=t, p="100")


def trade(e, t, px=94, sell=True, qty=8, number=None):
    send(e, t, "aster", "aggTrade", T=t, m=sell, p=px, q=qty, a=number or t)


def session(**params):
    e = AsterEngine(CFG, RULES.copy(), 0)
    e.on_trades_up([S], 0)
    quotes(e, 4900, **params)
    return e


def test_config_and_streams(tmp_path):
    cfg = load_config(Path("gap-aster.toml"))
    assert len(cfg.markets) == 26
    assert "depth20@100ms" in streams(cfg.markets)[1][1]
    assert all("wss://" in u for _, u in streams(cfg.markets))
    p = tmp_path / "invalid.toml"
    p.write_text(Path("gap-aster.toml").read_text().replace('"paper"', '"live"'))
    with pytest.raises(ValueError, match="paper/keep"):
        load_config(p)
    with pytest.raises(ValueError):
        AsterEngine(replace(cfg, after_max_hold="market"), RULES, 0)


def test_equal_contracts_only():
    x = dict(
        symbol=S,
        baseAsset="AKE",
        status="TRADING",
        contractType="PERPETUAL",
        quoteAsset="USDT",
        filters=[
            dict(filterType="LOT_SIZE", stepSize="1", minQty="1", maxQty="500"),
            dict(filterType="MARKET_LOT_SIZE", stepSize="1", minQty="1", maxQty="500"),
            dict(filterType="PRICE_FILTER", tickSize="0.1"),
            dict(filterType="MIN_NOTIONAL", notional=5),
            dict(filterType="PERCENT_PRICE", multiplierDown=".85", multiplierUp="1.15"),
        ],
    )
    assert rules_for([S], [x], [x]) == RULES
    for change in [
        dict(status="HALT"),
        dict(underlyingSubType=["STOCK"]),
        dict(baseAsset="OTHER"),
        dict(contractType="CURRENT_QUARTER"),
    ]:
        with pytest.raises(ValueError):
            rules_for([S], [x], [x | change])


def test_round_trip_depth_fees_funding_and_report(tmp_path, capsys):
    e = session(qty=3)
    store = StateStore(tmp_path / "state.json")
    resume(e, store)
    trade(e, 5499)  # order not active
    trade(e, 5501, px=95)
    trade(e, 5502, sell=False)
    assert not e.episodes
    trade(e, 5600)
    trade(e, 5601, number=5600)
    assert e.episodes[S].pdx_pos == 4
    trade(e, 6100)  # cancellation effective
    e.advance(6599)
    assert e.episodes[S].bn_pos == 0
    # The book received at the hedge timestamp comes after the scheduled hedge.
    depth(e, 6600, bid=90)
    ep = e.episodes[S]
    assert ep.bn_pos == -4 and ep.fills[-1]["px"] == pytest.approx(98.75)
    quotes(e, 9600, due=16000)
    assert ep.funding_pdx == pytest.approx(-0.8)
    assert ep.funding_bn == pytest.approx(0.4)
    trade(e, 10510, 101, False)
    assert ep.pdx_pos == 0 and ep.bn_pos == -4
    e.advance(11510)
    assert not e.episodes
    (rec,) = read_jsonl(store.episodes_path)
    assert rec["closed_at"] == 11510 and not rec["pnl_excluded"]
    assert [f["venue"] for f in read_jsonl(store.fills_path)] == ["aster", "binance"] * 2
    assert rec["pnl"] == pytest.approx(20 + 395 - 404 - 780 * 0.00005 - 799 * 0.0005 - 0.4)
    report(store)
    assert "集計対象 1 件" in capsys.readouterr().out


def test_short_flatten():
    e = session()
    trade(e, 5600, 106, False)
    e.advance(6600)
    assert e.episodes[S].bn_pos == 4
    quotes(e, 9600, due=16000)
    trade(e, 10510, 99, True)
    e.advance(11510)
    assert e.totals.episodes == 1 and e.totals.wins == 1


def test_hedge_rejects_insufficient_depth_without_reuse():
    e = session(qty=1)
    trade(e, 5600, qty=4)
    trade(e, 5700, qty=4)
    e.advance(6600)
    assert e.episodes[S].bn_pos == -2
    depth(e, 6650, qty=50, seq=4900)
    e.advance(6700)
    assert e.broker.counters.get("hedge_thin") == 1
    assert e.episode_record(e.episodes[S])["pnl_excluded"]
    depth(e, 8500)
    e.advance(8700)
    assert e.episodes[S].bn_pos == -4


def test_stale_or_missing_book_and_post_only():
    e = session()
    depth(e, 5400, "aster", bid=90, ask=94)
    e.advance(5600)
    assert (S, "entry_buy") not in e.broker.orders
    assert (S, "entry_sell") in e.broker.orders
    e = session()
    e.broker.depth[S].invalidate()
    e.advance(5500)
    assert not e.broker.orders
    e = session(aster_mark=120)
    e.advance(5500)
    assert not e.broker.orders
    e = session()
    trade(e, 6100)
    e.advance(7100)
    assert e.broker.counters.get("hedge_stale") == 1
    assert e.episodes[S].bn_pos == 0


def test_gap_invalidates_orders_and_excludes_open_position():
    e = session()
    trade(e, 5600)
    e.disconnect(5700)
    trade(e, 5800)
    assert not e.broker.orders and not e.md.bn_last
    assert e.episodes[S].pdx_pos == 4
    assert e.episode_record(e.episodes[S])["pnl_excluded"]


def test_resume_avoids_phantom_orders_and_other_configs(tmp_path):
    e = session()
    store = StateStore(tmp_path / "state.json")
    resume(e, store)
    trade(e, 5600)
    new = AsterEngine(CFG, RULES, 6000)
    resume(new, store)
    assert not new.broker.orders
    assert new.episodes[S].bn_pending == -4
    assert new.episode_record(new.episodes[S])["pnl_excluded"]
    with pytest.raises(ValueError):
        resume(AsterEngine(replace(CFG, order_usd=5), RULES, 7000), store)


def test_funding_unknown_and_stale_observation():
    e = session(due=0)
    trade(e, 5600)
    assert "funding_unknown" in e.episodes[S].flags
    send(e, 6000, "aster", "aggTrade", m=True, q=5, p=93, T=3500, a=5700)
    assert e.episodes[S].pdx_pos == 4
    assert "feed_gap" in e.episodes[S].flags


def test_resting_entry_stats_survive_restart(tmp_path):
    e = session()
    store = StateStore(tmp_path / "state.json")
    save = resume(e, store)
    e.advance(10000)
    save()
    assert store.load()["entry_samples"] == {S: 1}
    other = AsterEngine(CFG, RULES, 10500)
    save = resume(other, store)
    save()
    assert store.load()["entry_samples"] == {S: 1}
    assert store.load()["cumulative"]["orders_placed"] == 2


def test_minimum_hedge_notional_and_price_band():
    e = session()
    e.broker.rules[S] = replace(RULES[S], bn_min_usd=500, lower=0.97)
    e.advance(5500)
    assert (S, "entry_buy") not in e.broker.orders
    trade(e, 5600, 106, False)
    e.advance(6600)
    ep = e.episodes[S]
    assert ep.bn_pos == 0 and "hedge_size" in ep.flags and e.episode_record(ep)["pnl_excluded"]


@pytest.mark.parametrize("short", [False, True])
def test_small_binance_closes_after_split_aster_exit(short):
    e = session()
    e.broker.rules[S] = replace(RULES[S], bn_min_usd=250)
    trade(e, 5600, 106 if short else 94, not short)
    e.advance(6600)
    ep = e.episodes[S]
    assert ep.bn_pos == (4 if short else -4)
    quotes(e, 9600, due=16000)
    # Two pending closes, each below the minimum. The first only reduces the position.
    for t in (10510, 10520):
        trade(e, t, 99 if short else 101, short, qty=4)
    assert ep.pdx_pos == 0
    e.advance(11510)
    assert ep.bn_pos == (2 if short else -2)
    e.advance(11520)
    assert not e.episodes and e.totals.episodes == 1
    assert e.broker.counters.get("hedge_reduce_only") == 2
    assert not e.counters.get("hedge_failed")
    assert ep.fills[-1]["fee_rate"] == CFG.fees.bn_taker
    assert ep.fills[-1]["px"] == (99 if short else 101)


def test_resume_closes_binance_remainder_only_on_fresh_depth(tmp_path):
    store = StateStore(tmp_path / "state.json")
    e = session()
    resume(e, store)
    trade(e, 5600)
    quotes(e, 9600, due=16000)
    trade(e, 10510, 101, False)
    rules = {S: replace(RULES[S], bn_min_usd=500)}
    new = AsterEngine(CFG, rules, 10600)
    resume(new, store)
    new.advance(11600)
    assert new.broker.counters.get("hedge_stale") == 1
    depth(new, 13000, qty=1)
    new.advance(13600)
    assert new.broker.counters.get("hedge_thin") == 1
    depth(new, 15000)
    new.advance(15600)
    assert not new.episodes and not store.load()["episodes"]
    assert new.broker.counters.get("hedge_reduce_only") == 1
    (rec,) = read_jsonl(store.episodes_path)
    assert rec["pnl_excluded"] and "restarted" in rec["flags"]
    new.advance(21000)
    assert new.counters.get("hedge_failed") == 2 and new.totals.pnl == 0


@pytest.mark.parametrize("maker,pos,qty", [(0, -4, 1), (0, 4, 2), (0, -4, 5), (0, 0, 2), (2, -4, 2)])
def test_small_hedge_still_checks_lot_direction_and_remaining_position(maker, pos, qty):
    e = session()
    trade(e, 5600)
    e.advance(6600)
    e.broker.rules[S] = replace(RULES[S], bn_min_usd=1000, bn_min_qty=2)
    ep = e.episodes[S]
    ep.pdx_pos, ep.bn_pos, ep.bn_pending = maker, pos, qty
    fills = []
    e.broker._on_hedge = fills.append
    e.broker._apply_hedge(6600, RULES[S].info, BUY, qty)
    assert not fills[0].ok and fills[0].reason == "size"
