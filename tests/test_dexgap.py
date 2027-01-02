"""取引所ごとの価格差 bot (tbf/dexgap)。人工データだけ (通信しない)"""

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from tbf.dexgap import feed, venues
from tbf.dexgap.__main__ import XYZ_NAMES, DexMaker, load_config, map_universe, variant_path
from tbf.dexgap.engine import DexEngine
from tbf.dexgap.fast import LEAD_ALIVE_MS, LEAD_MS, FastPrices, bn_symbols
from tbf.dexgap.usual import MIN_SAMPLES, SAMPLE_MS, UsualGap
from tbf.dexgap.venues import VENUES, ExtendedTrades, Listing
from tbf.pdxgap import hyperliquid, metrics
from tbf.pdxgap.broker import PaperBroker
from tbf.pdxgap.feeds import FeedFatal, FeedStatus
from tbf.pdxgap.config import from_dict
from tbf.pdxgap.market import MarketData, MarketInfo, Scheduler
from tbf.pdxgap.report import compare_report, legs
from tbf.pdxgap.state import StateStore

ROOT = Path(__file__).resolve().parent.parent
T0 = 1_800_000_000_000
E18 = 10**18
BOTS = [(v, "gap-" + v) for v in VENUES]


def engine(venue="reya", **kw) -> DexEngine:
    cfg = load_config(ROOT / f"gap-{venue}.toml")
    md, sched = MarketData(), Scheduler(T0 - 1)
    eng = DexEngine(VENUES[venue], cfg, md, PaperBroker(cfg, md, sched), sched, **kw)
    eng.set_markets([MarketInfo("XYZ", "XYZ", 1.0, 0.01, 0.1, 10, 0.1)])
    eng.on_listing("XYZ", listing(), T0 - 1)
    eng.on_bn_premium([{"symbol": "XYZ", "markPrice": "100", "lastFundingRate": "0", "nextFundingTime": T0 + 3_600_000}], T0 - 1)
    return eng


def listing(mark=100.0, rate=0.0) -> Listing:
    return Listing("1", "XYZ", mark, rate, 0.01, 0.1, 0.1)


def hedge(eng, dt, mid):
    eng.on_hedge_book("XYZ", T0 + dt, [(mid - 0.01, 500)], [(mid + 0.01, 500)])


def start(eng, top=(99.9, 5, 100.1, 5)):
    hedge(eng, -100, 100.0)
    eng.on_top("XYZ", T0 - 50, top)
    eng.on_trades_up(["XYZ"], T0 - 50)
    eng.start(T0 - 1)
    eng.advance(T0 + 600)


def orders(eng):
    return {o["role"]: o for o in eng.broker.open_orders()}


# ---- 取引所の文の解釈


def test_reya_book_updates_and_only_live_matches_are_trades():
    v = VENUES["reya"](["A"])
    ch = "/v2/market/A/depth"
    snap = {"type": "subscribed", "channel": ch, "contents": {"symbol": "A", "type": "SNAPSHOT", "updatedAt": 1,
            "bids": [{"px": "100", "qty": "1"}, {"px": "99", "qty": "2"}], "asks": [{"px": "101", "qty": "3"}]}}
    assert v.handle(snap, 5) == [("A", 1, (100.0, 1.0, 101.0, 3.0))]
    upd = {"type": "channel_data", "channel": ch, "data": {"symbol": "A", "type": "UPDATE", "updatedAt": 2, "bids": [{"px": "100", "qty": "0"}], "asks": []}}
    assert v.handle(upd, 5) == [("A", 2, (99.0, 2.0, 101.0, 3.0))]
    row = dict(type="ORDER_MATCH", symbol="A", timestamp=1200, price="2", qty="3", side="B", sequenceNumber=8)
    ex = "/v2/market/A/perpExecutions"
    old = {"type": "subscribed", "channel": ex, "contents": {"data": [row]}}
    assert list(v.trades(old)) == [] and v.handle(old, 5) == [] and v.ack(old) == ex
    liq = {**row, "type": "LIQUIDATION"}
    assert list(v.trades({"type": "channel_data", "channel": ex, "data": [row, liq]})) == [("A", 1200, "2", "3", True, 8)]


def test_nado_numbers_are_exact_and_empty_side_invalidates():
    v = VENUES["nado"](["2"])
    msg = {"type": "best_bid_offer", "timestamp": str(7 * 10**6), "product_id": 2, "bid_price": str(47265 * E18), "bid_qty": str(E18),
           "ask_price": str(47266 * E18), "ask_qty": str(2 * E18)}
    assert v.handle(msg, 5) == [("2", 7, (47265.0, 1.0, 47266.0, 2.0))]
    assert v.handle({**msg, "bid_price": "0", "bid_qty": "0"}, 5) == [("2", 7, None)]
    (t,) = v.trades({"type": "trade", "product_id": 2, "timestamp": str(1200 * 10**6), "price": str(154538 * 10**16), "taker_qty": str(-3 * E18), "is_taker_buyer": False})
    assert t[:5] == ("2", 1200, 1545.38, 3.0, False)
    assert len({tag for tag, _ in v.subs()}) == 2 and v.ack({"result": None, "id": 5}) == 5


def test_edgex_version_gap_and_initial_trades():
    v = VENUES["edgex"](["1"])

    def depth(kind, a, b, bids):
        return {"type": "quote-event", "channel": "depth.1.15", "content": {"data": [
            {"contractId": "1", "depthType": kind, "startVersion": a, "endVersion": b, "bids": bids, "asks": [{"price": "101", "size": "1"}]}]}}

    assert v.handle(depth("SNAPSHOT", "1", "5", [{"price": "100", "size": "1"}]), 9) == [("1", 9, (100.0, 1.0, 101.0, 1.0))]
    assert v.handle(depth("CHANGED", "5", "6", [{"price": "100.5", "size": "2"}]), 9)[0][2][0] == 100.5
    with pytest.raises(venues.Resync):
        v.handle(depth("CHANGED", "9", "10", []), 9)
    row = dict(contractId="1", price="2", size="3", time="1200", isBuyerMaker=False, ticketId=8)
    msg = {"type": "quote-event", "channel": "trades.1", "content": {"dataType": "Snapshot", "data": [row]}}
    assert list(v.trades(msg)) == []
    msg["content"]["dataType"] = "changed"
    assert list(v.trades(msg)) == [("1", "1200", "2", "3", True, 8)]
    assert v.reply({"type": "ping", "time": "1"}) == {"type": "pong", "time": "1"}


def test_aster_takes_the_best_of_each_book_and_the_taker_side():
    v = VENUES["aster"](["AUSDT", "BUSDT"])
    ((tag, text),) = v.subs()
    assert text["method"] == "SUBSCRIBE" and text["params"] == ["ausdt@depth5@100ms", "ausdt@aggTrade", "busdt@depth5@100ms", "busdt@aggTrade"]
    assert VENUES["aster"].chunk * 2 <= 200      # 1 接続 200 本まで
    assert v.ack({"result": None, "id": tag}) == tag and v.ack({"e": "aggTrade"}) is None
    book = {"e": "depthUpdate", "E": 11, "s": "AUSDT", "b": [["100", "1"], ["99", "5"]], "a": [["101", "2"], ["102", "5"]]}
    assert v.handle(book, 12) == [("AUSDT", 11, (100.0, 1.0, 101.0, 2.0))]
    assert v.handle({**book, "a": []}, 12) == [("AUSDT", 11, None)] and v.handle({**book, "s": "ZUSDT"}, 12) == []
    row = {"e": "aggTrade", "s": "AUSDT", "T": 1200, "p": "2", "q": "3", "m": True, "a": 8}
    assert list(v.trades(row)) == [("AUSDT", 1200, "2", "3", False, 8)] and list(v.trades({**row, "m": False}))[0][4] is True
    with pytest.raises(venues.Resync):
        v.handle({"code": 2, "msg": "bad"}, 12)


def test_orders_outside_the_venue_price_band_are_not_placed():
    """Aster はマークから離れすぎた指値を断る。置けないものは置かず、前の指値も残さない"""
    eng = engine("aster")
    eng.usual = None
    eng.set_markets([replace(eng.markets["XYZ"], band=0.06)])
    start(eng)
    assert {"entry_buy", "entry_sell"} <= set(orders(eng))
    eng.on_listing("XYZ", listing(mark=102.0), T0 + 700)      # 買い 95 はマークから -6.9%、売り 105 は +2.9%
    eng._place_entries(eng.markets["XYZ"], 100.0, T0 + 5000)
    eng.advance(T0 + 6000)
    assert set(orders(eng)) == {"entry_sell"} and eng.counters.get("outside_band") > 0


def test_extended_sequence_gap_and_first_trades():
    v = VENUES["extended"](["B"])

    def top(seq):
        return {"type": "SNAPSHOT", "ts": 11, "seq": seq, "data": {"m": "B", "b": [{"p": "100", "q": "0.5"}], "a": [{"p": "101", "q": "0.1"}]}}

    assert v.handle(top(1), 5) == [("B", 11, (100.0, 0.5, 101.0, 0.1))]
    with pytest.raises(venues.Resync):
        v.handle(top(3), 5)
    rows = [dict(m="B", T=1200, p="2", q="3", S="SELL", i=8, tT=t) for t in ("TRADE", "LIQUIDATION")]
    x = ExtendedTrades(["B"])
    assert list(x.trades({"seq": 1, "data": rows})) == [] and list(x.trades({"seq": 2, "data": rows})) == [("B", 1200, "2", "3", False, 8)]
    assert x.url != v.url


# ---- 銘柄の一覧


def test_universe_uses_hyperliquid_names_and_units():
    rows = [Listing(str(i), b, 10.0, 0.0, 0.1, 1.0, 2.0, usd) for i, (b, usd) in enumerate((("BTC", 100.0), ("1000PEPE", 0.0), ("BONK", 0.0), ("NVDA", 0.0)))]
    uni = [{"name": "BTC", "szDecimals": 5}, {"name": "kPEPE", "szDecimals": 0}, {"name": "kBONK", "szDecimals": 0}]
    names, infos, miss = map_universe(rows, uni)
    by = {i.pdx: i for i in infos}
    assert names == {"0": "BTC", "1": "kPEPE", "2": "kBONK"} and miss == ["NVDA"]
    assert by["kPEPE"].ratio == 1 and by["kBONK"].ratio == 0.001
    assert by["BTC"].min_notional == 100 and by["kPEPE"].min_notional == 20
    assert [i.pdx for i in map_universe(rows, uni, ("BTC",))[1]] == ["BTC"]
    with pytest.raises(ValueError):
        map_universe([rows[0], rows[0].__class__("9", "BTC", 10.0, 0.0, 0.1, 1.0, 1.0)], uni)


def test_funding_rates_are_per_hour(monkeypatch):
    data = {
        "perpMarketDefinitions": [dict(symbol="ARUSDPERP", tickSize="0.1", qtyStepSize="0.1", minOrderQty="2")],
        "perpMarkets/summary": [dict(symbol="ARUSDPERP", status="TRADING", markPrice="10", fundingRate="0.001")],
        "symbols": {"data": {"symbols": {"A-PERP": dict(trading_status="live", price_increment_x18=str(E18), size_increment=str(E18), min_size=str(100 * E18))}}},
        "contracts": {"A-PERP_USDT0": dict(product_id=2, mark_price=10, funding_rate=0.0024)},
        "getTicker": {"data": [dict(contractId="1", markPrice="10", fundingRate="0.0004")]},
        "getMetaData": {"data": {"contractList": [dict(contractId="1", contractName="AUSDC", enableTrade=True, enableOpenPosition=True, enableDisplay=True,
                                                       fundingRateIntervalMin="240", tickSize="0.1", stepSize="0.1", minOrderSize="1")]}},
        "markets": {"data": [dict(name="A-USD", assetName="A", type="PERPETUAL", status="ACTIVE", isRfq=False, marketStats=dict(markPrice="10", fundingRate="0.0001"),
                                  tradingConfig=dict(minPriceChange="0.1", minOrderSizeChange="0.1", minOrderSize="1"))]},
    }
    filters = [dict(filterType="PRICE_FILTER", tickSize="0.1"), dict(filterType="LOT_SIZE", stepSize="0.1", minQty="1"),
               dict(filterType="MIN_NOTIONAL", notional="5"), dict(filterType="PERCENT_PRICE", multiplierUp="1.0500", multiplierDown="0.9500")]
    coin = dict(symbol="AUSDT", baseAsset="A", status="TRADING", contractType="PERPETUAL", underlyingSubType=[], filters=filters)
    data |= {
        "premiumIndex": [dict(symbol=s, markPrice="10", lastFundingRate="0.0004") for s in ("AUSDT", "AUSD1", "SUSDT")],
        "fundingInfo": [dict(symbol="AUSDT", fundingIntervalHours=4)],
        "exchangeInfo": {"symbols": [coin, {**coin, "symbol": "AUSD1"}, {**coin, "symbol": "SUSDT", "baseAsset": "S", "underlyingSubType": ["STOCK"]}]},
    }
    monkeypatch.setattr(venues, "get", lambda url: next(v for k, v in data.items() if url.endswith(k)))
    got = {v: venues.listings(v) for v in VENUES}
    assert all(len(r) == 1 and r[0].base == "A" for r in got.values())
    assert {v: r[0].funding_per_hour for v, r in got.items()} == pytest.approx({"reya": 1e-5, "nado": 1e-4, "edgex": 1e-4, "extended": 1e-4, "aster": 1e-4})
    assert got["aster"][0].band == 0.05 and got["aster"][0].min_usd == 5
    assert got["nado"][0].min_usd == 100


def test_xyz_markets_are_added_with_their_own_fee():
    rows = [Listing(str(i), b, 10.0, 0.0, 0.1, 1.0, 2.0) for i, b in enumerate(("BTC", "XAU", "NVDA_24_5", "TSLA", "ANT", "ANTHROPIC", "KO"))]
    uni = [{"name": "BTC", "szDecimals": 5}]
    xyz = [{"name": "xyz:GOLD", "szDecimals": 4, "deployerFeeScale": "1.0"}, {"name": "xyz:NVDA", "szDecimals": 3, "deployerFeeScale": "1.0", "growthMode": "enabled"},
           {"name": "xyz:BTC", "szDecimals": 3}, {"name": "xyz:TSLA", "szDecimals": 3, "isDelisted": True}, {"name": "xyz:ANT", "szDecimals": 3, "deployerFeeScale": "0.5"}]
    names, infos, miss = map_universe(rows, uni, (), xyz, 0.00045)
    assert list(names.values()) == ["BTC", "xyz:GOLD", "xyz:NVDA", "xyz:ANT"] and miss == ["TSLA", "ANTHROPIC", "KO"]
    assert [i.hedge_fee for i in infos] == [None, pytest.approx(0.0009), pytest.approx(0.00009), pytest.approx(0.000675)]
    assert list(map_universe(rows, uni)[0].values()) == ["BTC"]     # 設定に無ければ標準だけ


# ---- 売買


def test_entry_fill_hedge_exit_on_one_venue():
    done = []
    eng = engine(on_episode=done.append)
    start(eng)
    o = orders(eng)
    assert (o["entry_buy"]["price"], o["entry_sell"]["price"]) == (99.5, 100.5) and o["entry_buy"]["ahead"] is None
    eng.on_venue_trade("XYZ", T0 + 1000, T0 + 1000, False, 99.5, 50, "a")   # 同値は数えない
    assert not eng.episodes
    eng.on_venue_trade("XYZ", T0 + 1100, T0 + 1100, False, 99.4, 4, "b")
    eng.on_venue_trade("XYZ", T0 + 1100, T0 + 1100, False, 99.4, 4, "b")    # 同じ約定の 2 回目
    hedge(eng, 2000, 100.0)
    eng.advance(T0 + 2200)
    ep = eng.episodes["XYZ"]
    assert ep.pdx_pos == 2.0 and ep.bn_pos == -2.0
    assert [f["venue"] for f in ep.fills] == ["reya", "hyperliquid"]
    hedge(eng, 4900, 100.0)
    eng.advance(T0 + 5600)
    assert orders(eng)["exit"]["price"] == 100.0
    eng.on_venue_trade("XYZ", T0 + 6000, T0 + 6000, True, 100.1, 50, "c")
    hedge(eng, 6900, 100.0)
    eng.advance(T0 + 7100)
    (r,) = done
    # 2 枚 × 0.5 の値幅 - ヘッジの気配の幅 0.02 × 2 - Hyperliquid の手数料 2 回
    assert r["pnl"] == pytest.approx(1.0 - 0.04 - 2 * (99.99 + 100.01) * 0.00045) and r["alt_diff"] is None


def test_exit_moves_inside_instead_of_being_rejected_when_the_venue_trades_below():
    eng = engine()
    start(eng)
    eng.on_venue_trade("XYZ", T0 + 1100, T0 + 1100, True, 100.6, 4, "a")     # 売りから入る
    eng.on_top("XYZ", T0 + 1200, (99.80, 5, 99.85, 5))                       # 取引所はずっと基準 (100) より下
    hedge(eng, 4900, 100.0)
    eng.advance(T0 + 5600)
    assert orders(eng)["exit"]["price"] == 99.84 and eng.broker.counters.get("post_only_rejects") == 0


def test_no_fills_while_the_book_or_trades_are_missing():
    eng = engine()
    start(eng)
    eng.on_top("XYZ", T0 + 700, None)
    eng.on_venue_trade("XYZ", T0 + 800, T0 + 800, False, 99.0, 50, "a")
    eng.on_top("XYZ", T0 + 900, (99.9, 5, 100.1, 5))
    eng.on_trades_down(["XYZ"], T0 + 900)
    eng.on_venue_trade("XYZ", T0 + 950, T0 + 950, False, 99.0, 50, "b")
    assert not eng.episodes and eng.broker.counters.get("through_in_gap") == 2
    eng.on_top("XYZ", T0 + 960, (100.2, 5, 100.1, 5))    # 買いと売りが逆転
    assert not eng.md.book("XYZ").ok


def test_maker_funding_accrues_with_time_and_restart_does_not_invent_any():
    eng = engine()
    start(eng)
    eng.on_venue_trade("XYZ", T0 + 1100, T0 + 1100, False, 99.4, 4, "a")
    ep = eng.episodes["XYZ"]
    for i in range(0, 61):
        eng.on_listing("XYZ", listing(rate=0.001), T0 + 2000 + i * 60_000)
    assert ep.funding_pdx == pytest.approx(-2.0 * 100 * 0.001)     # 買い持ちはプラスの率を払う
    eng.on_listing("XYZ", listing(rate=0.001), T0 + 2000 + 60 * 60_000 + 600_000)
    assert ep.funding_pdx == pytest.approx(-0.2) and "maker_funding_gap" in ep.flags
    again = engine()
    again.restore(json.loads(json.dumps(eng.snapshot())))
    again.on_listing("XYZ", listing(rate=0.001), T0)
    assert again.episodes["XYZ"].funding_pdx == pytest.approx(-0.2)


def test_class_totals_and_fee_of_an_xyz_market():
    eng, m = engine("extended"), "xyz:CL"
    eng.set_markets([MarketInfo(m, m, 1.0, 0.01, 0.1, 10, 0.1, hedge_fee=0.00009)])
    eng.on_listing(m, listing(), T0 - 1)
    eng.on_bn_premium([{"symbol": m, "markPrice": "100", "lastFundingRate": "0", "nextFundingTime": T0 + 3_600_000}], T0 - 1)

    def hl(dt):
        eng.on_hedge_book(m, T0 + dt, [(99.99, 500)], [(100.01, 500)])

    hl(-100)
    eng.on_top(m, T0 - 50, (99.9, 5, 100.1, 5))
    eng.on_trades_up([m], T0 - 50)
    eng.start(T0 - 1)
    eng.advance(T0 + 600)
    eng.on_venue_trade(m, T0 + 1000, T0 + 1000, False, 98.9, 4, "a")
    hl(2000)
    hl(4900)
    eng.advance(T0 + 5600)
    eng.on_venue_trade(m, T0 + 6000, T0 + 6000, True, 100.1, 50, "b")
    hl(6900)
    eng.advance(T0 + 7100)
    t = eng.totals
    assert t.episodes == t.other_episodes == 1 and t.other_pnl == t.pnl
    assert t.fees == pytest.approx(2 * (99.99 + 100.01) * 0.00009)
    text = metrics.render(eng, [FeedStatus("x", True, (T0 + 7100) / 1000)], now=lambda: (T0 + 7100) / 1000)
    assert 'dexgap_class_closed{mode="paper",bot="gap-extended",class="株・商品など"} 1' in text and 'dexgap_class_closed{mode="paper",bot="gap-extended",class="コイン"} 0' in text


# ---- 速い置き直し


def fast_engine(how, ms=300):
    eng = engine("extended")
    eng.cfg = eng.broker.cfg = replace(eng.cfg, requote=how, paper=replace(eng.cfg.paper, order_latency_ms=ms))
    start(eng)
    eng.advance(T0 + 1000)
    assert {r: o["price"] for r, o in orders(eng).items()} == {"entry_buy": 99.0, "entry_sell": 101.0}
    return eng


def bbo(eng, dt, mid):
    eng._on_bbo("XYZ", T0 + dt, mid - 0.01, mid + 0.01)


def sell_trade(eng, dt, px, uid, qty=4):
    eng.on_venue_trade("XYZ", T0 + dt, T0 + dt, False, px, qty, uid)


def fill_usual(eng, gap):
    for i in range(MIN_SAMPLES):
        eng.usual.add("XYZ", T0 - 1000 - (MIN_SAMPLES - i) * SAMPLE_MS, gap)


def test_grid_keeps_a_stale_quote_but_hedge_mode_escapes_after_the_latency():
    for how, filled in (("grid", True), ("hedge", False)):
        eng = fast_engine(how)
        bbo(eng, 1500, 99.5)                       # Hyperliquid が 0.5% 下がる
        sell_trade(eng, 1900, 98.9, "late")        # 取り消しが効いた後
        assert bool(eng.episodes) is filled, how
        if how == "hedge":
            assert orders(eng)["entry_buy"]["price"] == 98.5 and orders(eng)["entry_sell"]["price"] == 101.0
    eng = fast_engine("hedge")
    bbo(eng, 1500, 99.5)
    sell_trade(eng, 1700, 98.9, "early")           # 取り消しが効く前に取られる
    assert eng.episodes


def test_small_moves_do_not_use_up_orders():
    eng = fast_engine("hedge")
    n = eng.broker.counters.get("orders_placed")
    bbo(eng, 1500, 99.85)
    hedge(eng, 4900, 99.85)
    eng.advance(T0 + 6000)                         # 格子でも、0.2% より小さいずれは動かさない
    assert eng.broker.counters.get("orders_placed") == n
    bbo(eng, 6500, 100.5)                          # 遠ざかる側は格子で直す
    assert orders(eng)["entry_buy"]["price"] == 99.0
    hedge(eng, 9900, 100.5)
    bbo(eng, 9950, 100.5)
    eng.advance(T0 + 11000)
    assert orders(eng)["entry_buy"]["price"] == 99.49


def test_lead_escapes_before_hyperliquid_moves_and_never_moves_toward_the_market():
    eng = fast_engine("lead")
    bbo(eng, 1000, 100.0)
    eng.on_lead("XYZ", T0 + 1000, 5000.0)          # 値段の水準は違ってよい
    eng.on_lead("XYZ", T0 + 1800, 5000.0)
    eng.on_lead("XYZ", T0 + 2000, 4975.0)          # Binance だけが 0.5% 下がる
    eng.advance(T0 + 2400)
    assert orders(eng)["entry_buy"]["price"] == 98.5 and orders(eng)["entry_sell"]["price"] == 101.0
    eng.on_lead("XYZ", T0 + 3000, 4975.0)          # Hyperliquid が付いて来なければ、格子で元に戻る
    hedge(eng, 4900, 100.0)
    eng.advance(T0 + 6000)
    assert orders(eng)["entry_buy"]["price"] == 99.0
    other = fast_engine("hedge")
    other.on_lead("XYZ", T0 + 1800, 5000.0)
    other.on_lead("XYZ", T0 + 2600, 4900.0)
    other.advance(T0 + 3000)
    assert orders(other)["entry_buy"]["price"] == 99.0


def test_exit_escapes_when_hyperliquid_runs_away():
    eng = fast_engine("hedge")
    sell_trade(eng, 1500, 98.9, "a")
    hedge(eng, 2400, 100.0)
    hedge(eng, 4900, 100.0)
    eng.advance(T0 + 5400)
    assert orders(eng)["exit"]["price"] == 100.0
    bbo(eng, 6000, 101.0)
    eng.advance(T0 + 6400)
    assert orders(eng)["exit"]["price"] == 101.0
    eng.on_venue_trade("XYZ", T0 + 6500, T0 + 6500, True, 100.5, 50, "b")
    assert eng.episodes


def test_lead_is_the_recent_move_only():
    f = FastPrices()
    assert f.lead("A", T0) == 1.0
    f.add_bn("A", T0, 100.0)
    assert f.lead("A", T0 + 100) == 1.0            # まだ比べる昔の値が無い
    f.add_bn("A", T0 + 1000, 99.0)
    assert f.lead("A", T0 + 1000) == pytest.approx(0.99)
    assert f.lead("A", T0 + 1000 + LEAD_MS) == 1.0
    f.add_bn("A", T0 + 5000, 98.0)
    assert f.lead("A", T0 + 5000 + LEAD_ALIVE_MS + 1) == 1.0
    f.set_bbo("A", T0, 1.0)
    f.set_book("A", T0 + 500, 2.0)
    assert f.hl["A"][1] == 1.0
    f.set_book("A", T0 + 1500, 2.0)
    assert f.hl["A"][1] == 2.0


def test_binance_symbols_need_both_the_name_and_the_price():
    def s(base):
        return {"baseAsset": base, "symbol": base + "USDT", "quoteAsset": "USDT", "status": "TRADING", "contractType": "PERPETUAL"}

    marks = {"BTC": 100.0, "kPEPE": 0.01, "xyz:GOLD": 3500.0, "xyz:QNT": 50.0, "HYPE": 30.0}
    px = {"BTCUSDT": 100.1, "1000PEPEUSDT": 0.01, "XAUUSDT": 3510.0, "QNTUSDT": 120.0}
    got = bn_symbols(marks, [s(b) for b in ("BTC", "1000PEPE", "XAU", "QNT")], px, XYZ_NAMES)
    assert got == {"BTC": "BTCUSDT", "kPEPE": "1000PEPEUSDT", "xyz:GOLD": "XAUUSDT"}


def test_bbo_subscription_and_messages():
    seen = []
    c = hyperliquid.HlConn("x", ["BTC"], lambda *a: None, lambda *a: seen.append(a))
    assert [s["type"] for s in c.subs()] == ["l2Book", "bbo"] and len(hyperliquid.HlConn("x", ["BTC"], lambda *a: None).subs()) == 1
    pending = {"BTC", "bbo BTC"}
    for s in c.subs():
        c.handle(json.dumps({"channel": "subscriptionResponse", "data": {"method": "subscribe", "subscription": s}}), T0, pending)
    assert not pending
    for t, bid in ((T0, {"px": "99", "sz": "1"}), (T0, None), (T0 - 60_000, {"px": "99", "sz": "1"})):
        c.handle(json.dumps({"channel": "bbo", "data": {"coin": "BTC", "time": t, "bbo": [bid, {"px": "101", "sz": "1"}]}}), T0 + 100, pending)
    assert seen == [("BTC", T0 + 100, 99.0, 101.0)]


def test_comparison_accounts_share_data_but_not_positions(tmp_path):
    def build():
        eng = engine("extended")
        DexMaker(VENUES["extended"]).attach(eng, eng.cfg, str(tmp_path / "state.json"))
        fill_usual(eng, 0.0)
        eng.restore({})
        eng.set_markets(list(eng.markets.values()))
        return eng

    eng = build()
    assert eng.variant == "C-300ms"
    assert sorted(x.variant for x in eng.mirrors) == ["A-300ms", "B-1000ms", "B-100ms", "B-300ms", "C-1000ms", "C-100ms", "C-300ms-補正なし"]
    start(eng)
    eng.advance(T0 + 1100)
    bbo(eng, 1500, 99.5)
    sell_trade(eng, 1900, 98.9, "a")               # 1 秒かかる口座と、5 秒ごとの口座だけが取られる
    assert {x.variant for x in (eng, *eng.mirrors) if x.episodes} == {"A-300ms", "B-1000ms", "C-1000ms"}
    text = metrics.render(eng, [FeedStatus("x", True, (T0 + 1900) / 1000)], now=lambda: (T0 + 1900) / 1000)
    assert 'dexgap_variant_open{mode="paper",bot="gap-extended",variant="A-300ms"} 1' in text
    assert 'dexgap_variant_open{mode="paper",bot="gap-extended",variant="C-300ms"} 0' in text
    again = build()                                # 再起動しても別々に続く
    assert {x.variant for x in (again, *again.mirrors) if x.episodes} == {"A-300ms", "B-1000ms", "C-1000ms"}


def usual_engine(tmp_path, gap=None):
    eng = engine("extended")
    eng.cfg = eng.broker.cfg = replace(eng.cfg, compare=False)
    DexMaker(VENUES["extended"]).attach(eng, eng.cfg, str(tmp_path / "state.json"))
    if gap is not None:
        fill_usual(eng, gap)
    return eng


def test_quotes_and_exit_are_centred_on_the_usual_gap(tmp_path):
    eng = usual_engine(tmp_path, -0.006)                     # いつも 0.6% 安い取引所
    start(eng, top=(99.39, 5, 99.41, 5))
    o = orders(eng)
    assert (o["entry_buy"]["price"], o["entry_sell"]["price"]) == (98.4, 100.4)   # 99.4 の ±1%
    sell_trade(eng, 1000, 98.9, "a")                         # 補正なしなら 99.0 で刺さっていた
    assert not eng.episodes
    sell_trade(eng, 1100, 98.3, "b")
    ep = eng.episodes["XYZ"]
    assert ep.usual_at_entry == pytest.approx(-0.006)
    hedge(eng, 2000, 100.0)
    hedge(eng, 4900, 100.0)
    eng.advance(T0 + 5600)
    assert orders(eng)["exit"]["price"] == 99.4              # ふだんの値段に戻ったら閉じる (100 まで待たない)
    assert eng.remaining_gap(ep, T0 + 5600)["book"] == pytest.approx(1 - 99.39 / 99.4)


def test_no_entry_until_the_usual_gap_is_known_or_when_it_is_too_big(tmp_path):
    for gap, why in ((None, "usual_unknown"), (0.05, "usual_too_big")):
        eng = usual_engine(tmp_path, gap)
        start(eng)
        assert eng.tradable("XYZ") == why and not orders(eng)


def test_usual_gap_is_a_trailing_median_that_survives_a_restart(tmp_path):
    u = UsualGap(1, tmp_path / "usual.json")
    for i in range(MIN_SAMPLES - 1):
        u.add("A", T0 + i * SAMPLE_MS, 0.001)
    u.add("A", T0 + (MIN_SAMPLES - 2) * SAMPLE_MS + 5, 9.0)  # 1 分に 1 回だけ
    now = T0 + (MIN_SAMPLES - 1) * SAMPLE_MS
    assert u.get("A", now) is None and u.get("B", now) is None
    for i in range(10):                                      # 短い大きなずれには引っ張られない
        u.add("A", now + i * SAMPLE_MS, 0.02)
    now += 9 * SAMPLE_MS
    assert u.get("A", now) == 0.001
    u.save(now)
    again = UsualGap(1, tmp_path / "usual.json")
    again.load(now)
    assert again.get("A", now) == 0.001
    assert u.get("A", now + 3_600_000) is None               # 窓から出れば忘れる
    (tmp_path / "usual.json").write_text("{")
    broken = UsualGap(1, tmp_path / "usual.json")
    broken.load(now)
    assert broken.get("A", now) is None


def test_engine_samples_the_book_once_a_minute(tmp_path):
    eng = usual_engine(tmp_path)
    start(eng, top=(99.39, 5, 99.41, 5))
    for i in range(MIN_SAMPLES + 1):
        hedge(eng, 1000 + i * SAMPLE_MS, 100.0)
        eng.advance(T0 + 5600 + i * SAMPLE_MS)
    assert eng.usual_gap("XYZ") == pytest.approx(-0.006) and eng.tradable("XYZ") is None
    assert (tmp_path / "usual.json").exists()
    text = metrics.render(eng, [FeedStatus("x", True, eng.sched.now / 1000)], now=lambda: eng.sched.now / 1000)
    assert 'dexgap_usual_gap_bps{market="XYZ"} -60.0' in text


def test_report_splits_entry_and_exit(tmp_path):
    def f(role, side, px):
        return {"role": role, "side": side, "qty": 2.0, "px": px}

    e = {"id": "1", "side": "buy", "entry_usd": 198.0, "pnl": 0.5, "closed_at": 1,
         "fills": [f("entry_buy", "buy", 99.0), f("hedge", "sell", 99.5), f("exit", "sell", 100.0), f("hedge", "buy", 100.2)]}
    assert legs(e) == pytest.approx((1.0, -0.4))
    flip = {"buy": "sell", "sell": "buy"}
    short = {**e, "side": "sell", "fills": [{**x, "side": flip[x["side"]]} for x in e["fills"]]}
    assert legs(short) == pytest.approx((-1.0, 0.4))
    store = StateStore(variant_path(str(tmp_path / "state.json"), "B-300ms"))
    store.append_episode(e)
    text = compare_report({"B-300ms": store})
    assert "閉じた 1 件、損益 +0.50 USD" in text and "入口の差 +0.51%、出口の差 -0.20%" in text


def test_requote_settings_are_checked():
    for bad in ({"requote": "x"}, {"requote_move": 0.05}, {"requote_move": 0}, {"usual_hours": -1}, {"usual_max": 0}):
        with pytest.raises(ValueError):
            from_dict({"hedge": "hyperliquid", "gap_pct": 0.01, **bad})
    assert [load_config(ROOT / f"gap-{v}.toml").requote for v in VENUES] == ["grid", "grid", "lead", "lead", "hedge"]
    assert {load_config(ROOT / f"gap-{v}.toml").usual_hours for v in VENUES} == {4}


# ---- 接続


class FakeWS:
    def __init__(self, msgs, sent):
        self.msgs, self.sent = list(msgs), sent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(json.loads(s))

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(0)
        if not self.msgs:
            raise OSError("closed")
        return json.dumps(self.msgs.pop(0))


def run_conn(monkeypatch, msgs, eng):
    sent, stop = [], asyncio.Event()
    monkeypatch.setattr(feed, "connect", lambda *a, **k: FakeWS(msgs, sent))
    monkeypatch.setattr(VENUES["nado"], "pace", 0)
    conn = feed.VenueConn("nado0", VENUES["nado"], {"2": "XYZ"}, eng)

    async def failed(self, stop):
        stop.set()

    monkeypatch.setattr(feed._Retry, "failed", failed)
    asyncio.run(conn.run(stop))
    return conn, sent


class Spy:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, a))


def test_connection_is_up_only_after_every_reply_and_invalidates_when_lost(monkeypatch):
    bbo = {"type": "best_bid_offer", "timestamp": "1", "product_id": 2, "bid_price": str(E18), "bid_qty": str(E18), "ask_price": str(2 * E18), "ask_qty": str(E18)}
    spy = Spy()
    _, sent = run_conn(monkeypatch, [{"result": None, "id": 4}, bbo, {"result": None, "id": 5}, bbo], spy)
    names = [n for n, _ in spy.calls]
    assert names == ["on_top", "on_trades_up", "on_top", "on_top", "on_trades_down"]
    assert spy.calls[3][1][2] is None and len(sent) == 2
    spy = Spy()
    run_conn(monkeypatch, [{"result": None, "id": 4}, bbo], spy)
    assert "on_trades_up" not in [n for n, _ in spy.calls]


def test_strategy_errors_stop_the_process(monkeypatch):
    class Broken(Spy):
        def on_trades_up(self, *a):
            raise ValueError("bug")

    with pytest.raises(FeedFatal):
        run_conn(monkeypatch, [{"result": None, "id": 4}, {"result": None, "id": 5}], Broken())


def test_every_market_is_received_once():
    for name, v in VENUES.items():
        maker = DexMaker(v)
        maker.names = {str(i): f"M{i}" for i in range(60)}
        conns = maker.conns(None, list(maker.names.values())[:55])
        for kind in ("books", "trades"):
            got = [m for c in conns if getattr(c, kind) for m in c.names.values()]
            assert len(got) == len(set(got)) == 55, name


# ---- 設定・監視


@pytest.mark.parametrize("venue,bot", BOTS)
def test_each_bot_has_its_own_config_service_metrics_and_page_entry(venue, bot):
    eng = engine(venue)
    start(eng)
    text = metrics.render(eng, [FeedStatus("x", True, (T0 + 600) / 1000)], now=lambda: (T0 + 600) / 1000)
    assert "dexgap_feed_last_message_timestamp_seconds{" in text  # alerts.yml が見る
    assert "dexgap_up{" in text and f'bot="{bot}"' in text and "pdxgap" not in text and "Paradex" not in text
    assert f'dexgap_closed{{mode="paper",bot="{bot}",gap_bp="{eng.cfg.gap_pct * 1e4:g}"}} 0' in text
    assert "Hyperliquid でヘッジ" in text
    assert (eng.cfg.mode, eng.cfg.hedge, eng.cfg.order_usd) == ("paper", "hyperliquid", 1000)
    unit = (ROOT / f"deploy/services/{bot}.service").read_text()
    assert f"tbf.dexgap {venue} run" in unit and f"StateDirectory=trade-bot-{bot if venue == 'aster' else venue + 'gap'}\n" in unit
    port = unit.split("# tbf-metrics-port: ")[1].split()[0]
    assert unit.count(port) == 2
    drop = re.search(r'unit!~\\"(.+?)\\"', (ROOT / "deploy/monitoring/alloy/config.alloy").read_text())[1].replace("\\\\\\\\", "\\")
    assert re.fullmatch(drop, f"{bot}.service")


def test_config_refuses_other_hedges_and_unsupported_exit(tmp_path):
    base = (ROOT / "gap-reya.toml").read_text()
    for bad in (base.replace('"hyperliquid"', '"binance"'), base.replace("maker = 0.00000\n", ""), 'after_max_hold = "market"\n' + base):
        p = tmp_path / "x.toml"
        p.write_text(bad)
        with pytest.raises(ValueError):
            load_config(p)
