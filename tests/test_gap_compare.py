"""Feed parity, independent depth consumption and Hyperliquid edge cases."""

from dataclasses import replace
from pathlib import Path

import pytest

from tbf.astergap.__main__ import dispatch, resume, scenarios, streams, summary
from tbf.astergap.hyperliquid import (
    HOUR,
    HyperliquidEngine,
    PublicFeed,
    price_limit,
    rules_for,
)
from tbf.astergap.markets import Rules, load_config
from tbf.astergap.paper import AsterEngine
from tbf.pdxgap.config import Config
from tbf.pdxgap.market import BUY, SELL, MarketInfo
from tbf.pdxgap.state import StateStore

S = "UNIUSDT"
CFG = Config(markets=(S,), exclude=())
RULES = {S: Rules(MarketInfo(S, S, 1.0, 0.00001, 1.0, 10.0, 1.0), 1.0, 1000.0, 0.8, 1.2, 1.0, 1000.0, 5.0)}


def book(t):
    return dict(e="depthUpdate", s=S, E=t, u=t, b=[[99, 8], [98, 8]], a=[[101, 8], [102, 8]])


def send_bn(engines, t):
    dispatch(engines, "binance", book(t), t)
    dispatch(engines, "binance", dict(e="markPriceUpdate", s=S, E=t, p=100, T=2 * HOUR, r="0"), t)
    dispatch(engines, "binance", dict(e="aggTrade", s=S, E=t, T=t, a=t, p=100), t)


def test_two_sizes_same_events_separate_orders_depth_and_state(tmp_path, capsys):
    engines = []
    stores = []
    for cfg, path in scenarios(CFG, tmp_path, True):
        engine = AsterEngine(cfg, RULES, 0)
        store = StateStore(path / "state.json")
        resume(engine, store)
        engine.on_trades_up([S], 0)
        engines.append(engine)
        stores.append(store)
    small, large = engines
    assert replace(small.cfg, order_usd=10000) == large.cfg
    send_bn(engines, 4900)
    dispatch(engines, "aster", book(4900), 4900)
    dispatch(engines, "aster", dict(e="markPriceUpdate", s=S, E=4900, p=100, T=HOUR, r=0), 4900)
    dispatch(engines, "aster", dict(e="aggTrade", s=S, E=5600, T=5600, a=1, m=True, p=94, q=300), 5600)
    assert small.episodes[S].entry_usd == 950
    assert large.episodes[S].entry_usd == 9975
    assert small.samples == large.samples == {S: 1}
    assert small.covered[S] == 1 and not large.covered[S]
    for e in engines:
        e.advance(6600)
    assert small.episodes[S].bn_pos == -10
    assert large.episodes[S].bn_pos == 0
    assert "hedge_thin" in large.episodes[S].flags
    assert large.broker.depth[S].bids[99] == 8 and small.broker.depth[S].bids[99] == 0
    assert (
        stores[0].load()["config"]["order_usd"] == 1000 and stores[1].load()["config"]["order_usd"] == 10000
    )
    summary(tmp_path, "aster")
    result = capsys.readouterr().out
    assert "1/1 (100.0%)" in result and "0/1 (0.0%)" in result
    assert "未確定" in result
    restored = AsterEngine(small.cfg, RULES, 7000)
    resume(restored, stores[0])
    assert restored.samples == restored.covered == {S: 1}
    with pytest.raises(ValueError):
        resume(HyperliquidEngine(small.cfg, RULES, 7000), stores[0])


@pytest.mark.parametrize(
    "p,tick,buy,sell",
    [
        (1.23456, 1e-5, 1.2345, 1.2346),
        (0.0123456, 0.00001, 0.01234, 0.01235),
        (123456.78, 0.00001, 123456, 123457),
        (99.9999, 0.0001, 99.999, 100),
    ],
)
def test_hl_tick(p, tick, buy, sell):
    assert price_limit(p, tick, BUY) == buy
    assert price_limit(p, tick, SELL) == sell


def test_hl_universe():
    cfg = load_config(Path("gap-hyperliquid.toml"), "hyperliquid")
    assert len(cfg.markets) == 10 and cfg.fees.pdx_maker == 0.00015
    assert streams(cfg.markets, "hyperliquid")[0] == ("hyperliquid", "wss://api.hyperliquid.xyz/ws")
    with pytest.raises(ValueError):
        load_config(Path("gap-hyperliquid.toml"))
    bn = [
        dict(
            symbol=S,
            baseAsset="UNI",
            contractType="PERPETUAL",
            status="TRADING",
            quoteAsset="USDT",
            filters=[
                dict(filterType="MARKET_LOT_SIZE", stepSize=".1", minQty=".1", maxQty="500"),
                dict(filterType="MIN_NOTIONAL", notional="5"),
            ],
        )
    ]
    native = dict(name="UNI", szDecimals=1)
    info = rules_for([S], [native], bn)[S].info
    assert (info.tick, info.size_step, info.min_notional) == (0.00001, 0.1, 10.0)
    with pytest.raises(ValueError):
        rules_for([S], [native | dict(isDelisted=True)], bn)


def trade(t, tid, side="A", px="94"):
    return dict(coin="UNI", time=t, tid=tid, side=side, px=px, sz="4")


def test_hl_feed_skips_old_replay_and_exact_duplicates():
    feed = PublicFeed([S], 100)
    msg = dict(channel="trades", data=[trade(99, 11), trade(110, 8), trade(110, 6, "B"), trade(110, 8)])
    events = list(feed.events(msg, 120))
    assert [x["a"] for x in events] == [8, 6]
    assert [x["m"] for x in events] == [True, False]
    assert not list(feed.events(msg, 130))


def test_hl_maker_and_hourly_oracle_funding():
    start = HOUR - 10000
    e = HyperliquidEngine(CFG, RULES, start)
    feed = PublicFeed([S], start)
    e.on_trades_up([S], start)

    def receive(t, ch, data):
        for d in feed.events(dict(channel=ch, data=data), t):
            e.frame("hyperliquid", d, t)

    def update(t):
        send_bn([e], t)
        receive(t, "activeAssetCtx", dict(coin="UNI", ctx=dict(markPx="100", oraclePx="99", funding="0.001")))
        receive(
            t,
            "l2Book",
            dict(coin="UNI", time=t, levels=[[dict(px="99", sz="10")], [dict(px="101", sz="12")]]),
        )

    update(start + 4900)
    receive(start + 5600, "trades", [trade(start + 5600, 100), trade(start + 5600, 9)])
    ep = e.episodes[S]
    assert ep.pdx_pos == 4 and ep.fills[0]["venue"] == "hyperliquid"
    update(start + 9600)
    e.advance(HOUR)
    assert ep.funding_pdx == pytest.approx(-0.396)
    receive(HOUR + 600, "trades", [trade(HOUR + 600, 4, "B", "101") | dict(sz="8")])
    e.advance(HOUR + 1600)
    assert not e.episodes and e.totals.episodes == 1 and not e.totals.excluded_unknown


@pytest.mark.asyncio
async def test_hl_fast_book_and_ack():
    import json
    from unittest.mock import AsyncMock

    feed = PublicFeed([S], 0)
    ws = AsyncMock()
    await feed.subscribe(ws)
    for call in ws.send.await_args_list:
        request = json.loads(call.args[0])
        sub = request["subscription"]
        assert sub.get("fast", False) == (sub["type"] == "l2Book")
        list(feed.events(dict(channel="subscriptionResponse", data=request), 50))
    assert not feed.pending


def test_threshold_experiment_preserves_other_settings(tmp_path):
    from tbf.astergap.thresholds import variants

    cases = variants(CFG, tmp_path, 1000, [50, 500, 750])
    assert [cfg.gap_pct for cfg, _ in cases] == [0.005, 0.05, 0.075]
    assert len({out for _, out in cases}) == 3
    for cfg, _ in cases:
        assert replace(cfg, order_usd=CFG.order_usd, gap_pct=CFG.gap_pct) == CFG
    for values in [[], [500, 500], [0], [5000]]:
        with pytest.raises(ValueError):
            variants(CFG, tmp_path, 1000, values)
