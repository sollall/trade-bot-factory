"""pdxgap のヘッジ先を Hyperliquid にしたとき 。人工データだけ (通信しない)"""

import json
import re
from pathlib import Path

import pytest

from tbf.pdxgap import hyperliquid as hl
from tbf.pdxgap import metrics
from tbf.pdxgap.broker import Fill, PaperBroker
from tbf.pdxgap.config import Config, from_dict, load_config
from tbf.pdxgap.feeds import FeedFatal, FeedStatus
from tbf.pdxgap.market import BUY, SELL, MarketData, MarketInfo, Scheduler
from tbf.pdxgap.strategy import ENTRY_BUY, ENTRY_SELL, EXIT, Engine

ROOT = Path(__file__).resolve().parent.parent
M, T0 = "XYZ-USD-PERP", 1_800_000_000_000
INFO = MarketInfo(pdx=M, bn="XYZ", ratio=1.0, tick=0.01, size_step=0.1, min_notional=10, bn_step=0.1)
ALT = MarketInfo(pdx=M, bn="1000XYZUSDT", ratio=0.001, tick=0.01, size_step=0.1, min_notional=10, bn_step=1)


def engine(shadow: bool = True) -> Engine:
    cfg = Config(hedge="hyperliquid", order_usd=950.0)
    md, sched = MarketData(), Scheduler(T0)
    eng = Engine(cfg, md, PaperBroker(cfg, md, sched), sched, shadow=MarketData() if shadow else None)
    eng.set_markets([INFO])
    if shadow:
        eng.shadow_infos = {M: ALT}
    md.marks[M], md.mark_times[M] = 100.0, T0
    eng.on_bn_premium([{"symbol": "XYZ", "markPrice": "100", "lastFundingRate": "0", "nextFundingTime": T0 + 3_600_000}], T0)
    return eng


def fill(role: str, side: int, qty: float, px: float, t: int) -> Fill:
    return Fill(M, role, side, qty, px, 0.0, t)


def book(eng: Engine, t: int, bids, asks) -> None:
    eng.on_hedge_book("XYZ", t, bids, asks)


def shadow_quote(eng: Engine, t: int, bid: float, ask: float) -> None:
    eng.on_shadow_quote_raw("1000XYZUSDT", t, json.dumps({"data": {"b": bid, "B": 9, "a": ask, "A": 9}}))


def test_universe_maps_names_units_and_skips_delisted():
    row = {"asset_kind": "PERP", "price_tick_size": "0.1", "order_size_increment": "1", "min_notional": "10"}
    pdx = [{"symbol": f"{b}-USD-PERP", "base_currency": b, **row} for b in ("BTC", "kPEPE", "BONK", "NVDA", "OLD")]
    uni = [{"name": "BTC", "szDecimals": 5}, {"name": "kPEPE", "szDecimals": 0}, {"name": "kBONK", "szDecimals": 0},
           {"name": "OLD", "szDecimals": 0, "isDelisted": True}]
    infos, miss = hl.map_universe(pdx, uni)
    by = {i.pdx: i for i in infos}
    assert by["BTC-USD-PERP"].bn == "BTC" and by["BTC-USD-PERP"].bn_step == pytest.approx(1e-5)
    assert (by["kPEPE-USD-PERP"].bn, by["kPEPE-USD-PERP"].ratio) == ("kPEPE", 1)
    assert (by["BONK-USD-PERP"].bn, by["BONK-USD-PERP"].ratio) == ("kBONK", 0.001)
    assert miss == ["NVDA-USD-PERP", "OLD-USD-PERP"]


def test_funding_is_hourly():
    (r,) = hl.premium_rows([{"name": "XYZ"}, {"name": "OLD", "isDelisted": True}], [{"markPx": "100", "funding": "0.0001"}, {}], T0 + 1)
    assert r["nextFundingTime"] == T0 + 3_600_000 and r["lastFundingRate"] == "0.0001"
    eng = engine()
    eng.on_fill(fill(ENTRY_BUY, BUY, 1.0, 95.0, T0))
    book(eng, T0 + 900, [(95.0, 5)], [(95.1, 5)])
    eng.advance(T0 + 1000)
    row = {"symbol": "XYZ", "markPrice": "100", "lastFundingRate": "0.0001"}
    eng.on_bn_premium([{**row, "nextFundingTime": T0 + 3_600_000}], T0 + 3_590_000)
    eng.on_bn_premium([{**row, "nextFundingTime": T0 + 7_200_000}], T0 + 3_601_000)
    assert eng.episodes[M].funding_bn == pytest.approx(0.01)   # 売り持ちはプラスの率を受け取る


def test_feed_reads_books_and_drops_late_or_broken_ones():
    got = []
    c = hl.HlConn("hl", ["XYZ"], lambda *a: got.append(a))

    def msg(t, bid="99"):
        return json.dumps({"channel": "l2Book", "data": {"coin": "XYZ", "time": t, "levels": [[{"px": bid, "sz": "1"}], [{"px": "101", "sz": "2"}]]}})

    pending = {"XYZ"}
    c.handle(json.dumps({"channel": "subscriptionResponse", "data": {"subscription": {"type": "l2Book", "coin": "XYZ"}}}), T0, pending)
    assert not pending
    c.handle(msg(T0), T0 + 300, pending)
    assert got == [("XYZ", T0 + 300, [(99.0, 1.0)], [(101.0, 2.0)])]
    c.handle(msg(T0), T0 + 6000, pending)        # 遅れて届いた
    c.handle(msg(T0, bid="102"), T0, pending)    # 買いと売りが逆転
    c.handle('{"channel":"l2Book","data":{}}', T0, pending)
    assert len(got) == 1 and c.late == 1 and c.status.decode_errors == 1

    def boom(*_):
        raise ValueError("strategy bug")

    c.on_book = boom
    with pytest.raises(FeedFatal):
        c.handle(msg(T0), T0, pending)


def test_reference_is_the_mid_of_the_book():
    eng = engine()
    book(eng, T0 + 1, [(99.0, 1)], [(101.0, 1)])
    assert eng.md.ref_price(INFO, T0 + 2, 10_000) == 100.0
    assert eng.md.ref_price(INFO, T0 + 20_000, 10_000) is None


def test_hedge_sweeps_the_book_seen_at_hedge_time_and_retries_the_rest():
    eng = engine()
    book(eng, T0 + 900, [(95.0, 2.0), (94.0, 3.0)], [(96.0, 1.0)])
    eng.on_fill(fill(ENTRY_BUY, BUY, 8.0, 95.0, T0))
    book(eng, T0 + 1500, [(93.0, 10.0)], [(96.0, 1.0)])   # ヘッジの時刻 (+1000) より後の板は使わない
    ep = eng.episodes[M]
    assert ep.bn_pos == -5.0 and ep.fills[-1]["px"] == pytest.approx((2 * 95 + 3 * 94) / 5)
    assert ep.fills[-1]["venue"] == "hyperliquid" and ep.fills[-1]["fee_rate"] == 0.00045
    eng.advance(T0 + 3000)
    assert ep.bn_pos == -8.0 and ep.fills[-1]["px"] == 93.0 and ep.bn_pending == 0
    assert eng.broker.counters.get("hedge_book_short") == 1


def test_same_book_is_not_used_twice():
    eng = engine()
    book(eng, T0 + 900, [(95.0, 2.0), (94.0, 3.0)], [(96.0, 1.0)])
    eng.on_fill(fill(ENTRY_BUY, BUY, 2.0, 95.0, T0))
    eng.on_fill(fill(ENTRY_BUY, BUY, 1.0, 95.0, T0 + 10))
    eng.advance(T0 + 1100)
    assert [f["px"] for f in eng.episodes[M].fills if f["role"] == "hedge"] == [95.0, 94.0]


def test_binance_is_recorded_for_comparison_only():
    done = []
    eng = engine()
    eng.on_episode = done.append
    # 走った瞬間に Hyperliquid だけ 97 まで下がり、Binance は 100 のまま (1000 倍の単位)
    book(eng, T0 + 900, [(97.0, 50)], [(97.1, 50)])
    shadow_quote(eng, T0 + 900, 100_000, 100_010)
    eng.on_fill(fill(ENTRY_BUY, BUY, 1.0, 95.0, T0))
    eng.advance(T0 + 1000)
    book(eng, T0 + 9900, [(99.9, 50)], [(100.0, 50)])
    shadow_quote(eng, T0 + 9900, 99_990, 100_000)
    eng.on_fill(fill(EXIT, SELL, 1.0, 100.0, T0 + 9000))
    eng.advance(T0 + 11_000)
    (r,) = done
    fees = (97 + 100) * 0.00045
    assert r["pnl"] == pytest.approx(5 - 3 - fees)
    assert r["alt_diff"] == pytest.approx(3 + fees - (100 + 100) * 0.0005)
    assert [f["alt_px"] for f in r["fills"] if f["role"] == "hedge"] == pytest.approx([100.0, 100.0])


def test_missing_or_broken_binance_does_not_stop_the_bot():
    for raw in (None, '{"data":{}}'):
        eng = engine()
        if raw:
            eng.on_shadow_quote_raw("1000XYZUSDT", T0 + 900, raw)
        book(eng, T0 + 900, [(95.0, 50)], [(95.1, 50)])
        eng.on_fill(fill(ENTRY_SELL, SELL, 1.0, 105.0, T0))
        eng.advance(T0 + 1000)
        ep = eng.episodes[M]
        assert ep.bn_pos == 1.0 and ep.alt_missing == 1 and eng.episode_record(ep)["alt_diff"] is None


def test_state_of_another_hedge_venue_is_refused():
    eng = engine()
    with pytest.raises(SystemExit):
        eng.restore({"totals": {}})              # Binance でヘッジしていた頃の状態
    eng.restore({})
    eng.restore(eng.snapshot())


def test_metrics_mark_which_leg_is_which():
    eng = engine()
    book(eng, T0 + 900, [(95.0, 50)], [(95.1, 50)])
    eng.on_fill(fill(ENTRY_BUY, BUY, 1.0, 95.0, T0))
    eng.advance(T0 + 1000)
    text = metrics.render(eng, [FeedStatus("hyperliquid_book", True, (T0 + 1000) / 1000)], now=lambda: (T0 + 1000) / 1000)
    legs = {re.search(r'leg="(\w+)"', x)[1]: x for x in text.splitlines() if x.startswith("gap_paper_position_qty{")}
    assert 'venue="paradex"' in legs["entry"] and float(legs["entry"].split()[-1]) == 1
    assert 'venue="hyperliquid"' in legs["hedge"] and float(legs["hedge"].split()[-1]) == -1
    assert "Hyperliquid でヘッジ" in text
    page = (ROOT / "deploy/monitoring/grafana/dashboards/pdxgap.json").read_text()
    assert 'pdxgap_position{venue=\\"hyperliquid\\"}' in page and "binance" not in page


def test_pdxgap_hedges_only_on_hyperliquid(tmp_path):
    c = load_config(ROOT / "gap-paradex.toml")
    assert (c.mode, c.hedge, c.order_usd, c.hedge_taker) == ("paper", "hyperliquid", 1000, 0.00045)
    p = tmp_path / "x.toml"
    p.write_text("order_usd = 500\n")          # hedge を書いていない古い設定も Binance にはしない
    assert load_config(p).hedge == "hyperliquid"
    p.write_text('hedge = "binance"\n')
    with pytest.raises(ValueError):
        load_config(p)
    with pytest.raises(ValueError):
        from_dict({"hedge": "okx"})
    with pytest.raises(ValueError):
        from_dict({"hedge": "hyperliquid", "fees": {"hl_taker": 0.045}})


def test_service_starts_fresh_beside_the_old_binance_records():
    unit = (ROOT / "deploy/services/gap-paradex.service").read_text()
    assert "PDXGAP_STATE=/var/lib/trade-bot-pdxgap/hl/state.json" in unit and "PDXGAP_CONFIG=/var/lib/trade-bot-pdxgap/hl/pdxgap.toml" in unit
    assert "StateDirectory=trade-bot-pdxgap trade-bot-pdxgap/hl\n" in unit
