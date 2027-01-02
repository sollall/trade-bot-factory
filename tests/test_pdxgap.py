"""tbf/pdxgap (Paradex の離した指値 + Binance のヘッジ) の paper の約定判定と戦略。人工データだけ (通信しない)"""

import asyncio
import json
from dataclasses import replace

import pytest

from tbf.pdxgap import metrics, sbe
from tbf.pdxgap.broker import LiveBroker, PaperBroker, make_broker
from tbf.pdxgap.config import Config, PaperParams, from_dict, load_config
from tbf.pdxgap.feeds import FeedFatal, FeedStatus, _call, bn_stream_symbol, split_channels
from tbf.pdxgap.market import BUY, SELL, MarketData, MarketInfo, Scheduler, map_universe
from tbf.pdxgap.report import build_report, read_episodes
from tbf.pdxgap.state import StateStore, read_jsonl
from tbf.pdxgap.strategy import ENTRY_BUY, ENTRY_SELL, EXIT, Engine

M, BN = "XYZ-USD-PERP", "XYZUSDT"
T0 = 1_800_000_000_000  # 5 秒の格子ちょうど
INFO = MarketInfo(pdx=M, bn=BN, ratio=1.0, tick=0.01, size_step=0.1, min_notional=10, bn_step=0.1, band=0.1)


def cfg(**kw) -> Config:
    """仕組みを確かめるテスト用: 片側 950 USD (買い 95.00 × 10 枚)、取得割合 100%"""
    base = dict(order_usd=950.0, entry_fill_fraction=1.0, exit_fill_fraction=1.0)
    return Config(**{**base, **kw})


class H:
    """人工の時計で、Paradex のフレームと Binance の値段を流す"""

    def __init__(self, c: Config | None = None, info: MarketInfo = INFO, store: StateStore | None = None):
        self.cfg = c or cfg()
        self.md, self.sched = MarketData(), Scheduler(T0 - 1)
        self.broker = make_broker(self.cfg, self.md, self.sched)
        self.episodes, self.fills, self.gaps = [], [], []
        self.store = store
        self.eng = Engine(
            self.cfg, self.md, self.broker, self.sched,
            on_change=(lambda: store.save(self.eng.snapshot())) if store else (lambda: None),
            on_episode=(store.append_episode if store else self.episodes.append), on_fill_log=self.fills.append,
            on_gap=self.gaps.append, written_ids=store.episode_ids() if store else None,
        )
        self.eng.set_markets([info])
        self.md.marks[M] = 100.0
        self.md.trades_ok[M] = True
        self.md.bn_premium[BN] = {"symbol": BN, "markPrice": "100", "lastFundingRate": "0.0001", "nextFundingTime": T0 + 3_600_000, "_polled": T0 - 1}
        self.seq = 0
        self.tid = 0

    def at(self, dt: int) -> int:
        t = T0 + dt
        self.eng.advance(t)
        return t

    def bn(self, dt: int, last: float, bid: float | None = None, ask: float | None = None, bq: float = 100, aq: float = 100):
        t = self.at(dt)
        self.md.add_bn_trade(BN, t, t, last)
        self.md.set_bn_quote(BN, t, bid if bid is not None else last - 0.01, bq, ask if ask is not None else last + 0.01, aq)

    def book(self, dt: int, bids, asks):
        self.seq += 1
        return self.eng.on_pdx_frame(sbe.decode_frame(sbe.encode_book(M, self.seq, bids, asks, snapshot=True)), T0 + dt)

    def trade(self, dt: int, side: str, px: float, sz: float, ttype: str = "FILL", created: int | None = None):
        self.tid += 1
        f = sbe.encode_trade(M, side, px, sz, T0 + (dt if created is None else created), ttype, trade_id=f"x{self.tid}")
        self.eng.on_pdx_frame(sbe.decode_frame(f), T0 + dt)

    def start(self, bids=((99.0, 1.0),), asks=((101.0, 1.0),)):
        """t=0 で Binance 100、板を置いて、最初の格子 (t=0) で指値を置く → 500ms 後に効く"""
        self.bn(-100, 100.0)
        self.book(-50, list(bids), list(asks))
        self.eng.start(T0 - 1)
        self.at(600)

    def orders(self):
        return {o["role"]: o for o in self.broker.open_orders()}

    def paradex(self):
        return [f for f in self.fills if f["venue"] == "paradex"]

    def binance(self):
        return [f for f in self.fills if f["venue"] == "binance"]


# ---- SBE と板


def test_sbe_roundtrip():
    d = sbe.decode_frame(sbe.encode_trade(M, "SELL", 94.5, 1.25, 123456, "RPI", trade_id="abc"))
    assert (d["tid"], d["m"], d["side"], d["px"], d["sz"], d["created"], d["type"], d["id"]) == (sbe.TRADE, M, "SELL", 94.5, 1.25, 123456, "RPI", "abc")
    b = sbe.decode_frame(sbe.encode_book(M, 7, [(99.0, 1.5)], [(101.0, 2.0), (102.0, 3.0)], snapshot=False))
    assert (b["seq"], b["pkg"], b["bids"], b["asks"]) == (7, 1, [(99.0, 1.5)], [(101.0, 2.0), (102.0, 3.0)])
    assert sbe.decode_frame(sbe.encode_summary(M, 100.5))["mark"] == 100.5
    assert sbe.decode_frame(sbe.encode_funding(M, 12.5))["index"] == 12.5
    with pytest.raises(sbe.SbeError):
        sbe.decode_frame(sbe.encode_trade(M, "BUY", 1, 1, 1)[:20])


def test_book_seq_gap_is_reported_and_book_is_unusable_until_snapshot():
    h = H()
    h.book(0, [(99.0, 1.0)], [(101.0, 1.0)])
    seq = h.seq
    ok = h.eng.on_pdx_frame(sbe.decode_frame(sbe.encode_book(M, seq + 1, [(99.0, 0.0)], [], snapshot=False)), T0)
    assert ok is None and h.md.book(M).best_bid() is None
    gap = h.eng.on_pdx_frame(sbe.decode_frame(sbe.encode_book(M, seq + 5, [(98.0, 1.0)], [], snapshot=False)), T0)
    assert gap == M and not h.md.book(M).ok
    assert h.eng.counters.get("book_seq_gaps") == 1


def test_map_universe_names_and_multipliers():
    pdx = [
        {"symbol": s, "base_currency": b, "asset_kind": "PERP", "price_tick_size": "0.1", "order_size_increment": "1", "min_notional": "10", "price_bands_width": "0.05"}
        for s, b in (("BTC-USD-PERP", "BTC"), ("kPEPE-USD-PERP", "kPEPE"), ("BONK-USD-PERP", "BONK"), ("NG-USD-PERP", "NG"), ("BTC-USD-100000-C", "BTC"))
    ]
    filt = [{"filterType": "LOT_SIZE", "stepSize": "0.001"}, {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.01"}]
    bn = [
        {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING", "filters": filt},
        {"symbol": "1000PEPEUSDT", "baseAsset": "1000PEPE", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING", "filters": []},
        {"symbol": "1000BONKUSDT", "baseAsset": "1000BONK", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING", "filters": []},
    ]
    infos, miss = map_universe(pdx, bn)
    by = {i.pdx: i for i in infos}
    assert by["BTC-USD-PERP"].bn == "BTCUSDT" and by["BTC-USD-PERP"].ratio == 1 and by["BTC-USD-PERP"].bn_step == 0.01
    assert by["kPEPE-USD-PERP"].bn == "1000PEPEUSDT" and by["kPEPE-USD-PERP"].ratio == 1
    assert by["BONK-USD-PERP"].bn == "1000BONKUSDT" and by["BONK-USD-PERP"].ratio == 1 / 1000
    assert miss == ["NG-USD-PERP"]


def test_ratio_check_excludes_different_assets():
    h = H()
    assert h.eng.tradable(M) is None
    h.md.marks[M] = 13.0  # Binance の mark は 100: 別物
    assert h.eng.check_ratios() == [M] and h.eng.tradable(M) == "excluded"
    assert Config().exclude == ("BB-USD-PERP",)


# ---- 入口


def test_defaults_follow_the_main_evaluation():
    c = Config()
    assert (c.order_usd, c.entry_fill_fraction, c.exit_fill_fraction) == (10000.0, 0.5, 0.5)
    t = load_config("gap-paradex.toml")
    # ヘッジ先を Hyperliquid にした版の額は 1,000 USD (2027-01-02)
    assert (t.hedge, t.order_usd, t.entry_fill_fraction, t.exit_fill_fraction) == ("hyperliquid", 1000, 0.5, 0.5)


def test_entry_prices_are_rounded_outward_and_take_effect_after_latency():
    h = H()
    h.bn(-100, 100.003)
    h.book(-50, [(99.0, 1.0)], [(101.0, 1.0)])
    h.eng.start(T0 - 1)
    h.at(0)
    assert h.orders() == {}  # 置いたのは t=0。効くのは 500ms 後
    h.at(499)
    assert h.orders() == {}
    h.at(500)
    o = h.orders()
    assert o[ENTRY_BUY]["price"] == 95.0 and o[ENTRY_SELL]["price"] == 105.01  # 95.00285 → 95.00、105.00315 → 105.01
    assert o[ENTRY_BUY]["qty"] == 10.0 and o[ENTRY_SELL]["qty"] == 9.0
    assert o[ENTRY_BUY]["since"] == T0 + 500


def test_grid_uses_only_the_price_received_before_the_grid_time():
    h = H()
    h.book(-50, [(99.0, 1.0)], [(101.0, 1.0)])
    h.bn(-100, 100.0)
    h.eng.start(T0 - 1)
    # ループが遅れて、格子 (t=0) を処理する前に t=30 の値段が届いた: 入れる前に時計を進めるので、格子は 100 で置く
    h.eng.on_bn_trade(BN, T0 + 30, T0 + 30, 200.0)
    h.at(600)
    assert h.orders()[ENTRY_BUY]["price"] == 95.0


def test_trade_before_order_is_live_does_not_fill():
    h = H()
    h.start()
    h.trade(700, "SELL", 94.0, 5.0, created=400)
    assert h.fills == []


def test_through_volume_times_fraction_and_ahead_is_only_recorded():
    h = H(cfg(entry_fill_fraction=0.5))
    # 買い 95.00 より前 (96 に 2 枚、95 に 1 枚) は記録するだけで、取得からは引かない
    h.start(bids=[(99.0, 0.0001), (96.0, 2.0), (95.0, 1.0), (94.0, 50.0)])
    assert h.orders()[ENTRY_BUY]["ahead"] == pytest.approx(3.0001)
    h.trade(700, "SELL", 94.99, 2.5)       # 2.5 × 50% = 1.2 (刻み 0.1 で切り下げ)
    h.trade(800, "SELL", 94.5, 30.0)       # 残り 8.8 まで
    assert [f["qty"] for f in h.paradex()] == [1.2, 8.8]
    assert h.paradex()[0]["px"] == 95.0 and h.paradex()[0]["ahead"] == pytest.approx(3.0001)
    assert h.eng.episodes[M].ahead_at_entry == pytest.approx(3.0001)


def test_rpi_liquidation_equal_price_and_wrong_side_do_not_fill():
    h = H()
    h.start()
    h.trade(700, "SELL", 94.0, 5.0, "RPI")
    h.trade(710, "SELL", 94.0, 5.0, "LIQUIDATION")
    h.trade(720, "SELL", 95.0, 5.0)       # 同値は通過ではない
    h.trade(730, "BUY", 94.0, 5.0)        # 買いの約定では自分の買いは約定しない
    assert h.fills == []
    assert h.broker.counters.get("through_not_fill_rpi") == 1 and h.broker.counters.get("through_not_fill_liquidation") == 1


def test_duplicate_trade_id_is_counted_once():
    h = H()
    h.start(bids=[(99.0, 0.0)])
    f = sbe.encode_trade(M, "SELL", 94.0, 1.0, T0 + 700, "FILL", trade_id="same")
    h.eng.on_pdx_frame(sbe.decode_frame(f), T0 + 700)
    h.eng.on_pdx_frame(sbe.decode_frame(f), T0 + 710)
    assert [x["qty"] for x in h.fills] == [1.0]


def test_no_fills_while_book_or_trade_channel_is_broken():
    h = H()
    h.start(bids=[(99.0, 0.0)])
    h.md.book(M).invalidate()                 # 指値を置いたあとに板が欠けた
    h.trade(700, "SELL", 90.0, 1.0)
    assert h.fills == []
    h.book(750, [(99.0, 1.0)], [(101.0, 1.0)])
    h.eng.on_trades_down([M], T0 + 800)       # 約定のチャンネルが切れた
    h.trade(900, "SELL", 90.0, 1.0)
    assert h.fills == [] and h.broker.counters.get("through_in_gap") == 2
    h.eng.on_trades_up([M], T0 + 2800)        # つなぎ直して購読が終わった: 欠損区間を記録
    assert h.gaps == [{"market": M, "from": T0 + 800, "to": T0 + 2800, "sec": 2.0, "open_episode": False}]
    assert h.eng.totals.gaps == 1
    h.trade(2900, "SELL", 90.0, 1.0)
    assert [f["qty"] for f in h.paradex()] == [1.0]


def test_first_fill_cancels_entries_after_latency_from_trade_time_and_late_fills_add_up_to_cap():
    h = H()
    h.start(bids=[(99.0, 0.0)])
    # 最初の約定は t=1000 にできたが、届いたのは t=1300。取り消しは約定の時刻から 500ms = 1500 に効く
    h.trade(1300, "SELL", 94.0, 4.0, created=1000)
    assert len(h.eng.episodes) == 1
    h.trade(1400, "SELL", 93.0, 100.0)        # 取り消しが効く前: 残り 6 枚まで
    h.trade(1700, "SELL", 92.0, 100.0, created=1550)   # 取り消しが効いた後
    ep = h.eng.episodes[M]
    assert ep.pdx_pos == 10.0 and ep.entry_usd == pytest.approx(950.0)
    assert ENTRY_BUY not in h.orders() and ENTRY_SELL not in h.orders()
    h.bn(5000, 100.0)
    h.at(10_600)
    assert ENTRY_BUY not in h.orders()        # 閉じ終わるまで入口は置かない


def test_late_arriving_fill_after_cancel_is_counted_and_reported():
    h = H()
    h.start(bids=[(99.0, 0.0)])
    h.trade(1000, "SELL", 94.0, 4.0)          # 入口の取り消しは 1500 に効く
    h.at(1600)
    h.trade(1700, "SELL", 93.0, 1.0, created=1400)    # 取り消しのあとに届いたが、できたのは効いていた間
    assert h.eng.totals.late_fills == 1 and h.eng.totals.late_fill_usd == pytest.approx(95.0)
    assert "late_fill" in h.eng.episodes[M].flags


def test_max_open_usd_is_checked_on_every_fill():
    other = replace(INFO, pdx="ABC-USD-PERP", bn="ABCUSDT")
    h = H(cfg(max_open_usd=500.0))
    h.eng.set_markets([INFO, other])
    h.md.marks["ABC-USD-PERP"] = 100.0
    h.md.trades_ok["ABC-USD-PERP"] = True
    h.md.bn_premium["ABCUSDT"] = {"symbol": "ABCUSDT", "markPrice": "100"}
    h.md.add_bn_trade("ABCUSDT", T0 - 100, T0 - 100, 100.0)
    h.start(bids=[(99.0, 0.0)])
    assert len(h.broker.open_orders()) == 4
    h.trade(1000, "SELL", 94.0, 100.0)        # 950 USD ぶん来たが、上限 500 (持ち高の額はマーク 100 で数える) まで
    assert h.eng.episodes[M].pdx_pos == 5.0
    assert h.broker.counters.get("through_over_max_open") == 1 and h.eng.counters.get("max_open_reached") == 1
    h.at(1600)                                # 全銘柄の入口を約定の時刻から取り消した
    assert not [o for o in h.broker.open_orders() if o["role"].startswith("entry")]


# ---- ヘッジ


def test_hedge_uses_quote_at_scheduled_time_and_worst_trade_for_over_display():
    h = H()
    h.start(bids=[(99.0, 0.0)])
    h.trade(1000, "SELL", 94.0, 3.0)          # Paradex で 3 枚買い → t=2000 に Binance で 3 枚売り
    h.bn(1500, 96.0, bid=95.9, ask=96.1, bq=2.0)
    # 予定時刻 (2000) より後に届いた気配は使わない
    h.eng.on_bn_quote_raw(BN, T0 + 2100, json.dumps({"stream": "xyzusdt@bookTicker", "data": {"b": "90", "B": "100", "a": "91", "A": "100"}}))
    ep = h.eng.episodes[M]
    assert ep.bn_pos == -2.0
    assert h.binance()[0]["px"] == 95.9 and h.binance()[0]["qty"] == 2.0
    # 表示を超えた 1 枚は、その後 1 秒 (2000〜3000) の約定の最悪値 (売りなので最安) で、受信で 3 秒待ってから
    h.md.add_bn_trade(BN, T0 + 2600, T0 + 2500, 95.5)
    h.md.add_bn_trade(BN, T0 + 2800, T0 + 2700, 95.2)
    h.md.add_bn_trade(BN, T0 + 3300, T0 + 3200, 90.0)   # 窓の外
    h.at(5999)
    assert ep.bn_pos == -2.0
    h.at(6000)
    assert ep.bn_pos == -3.0
    over = h.binance()[1]
    assert over["px"] == 95.2 and over["over"] is True and "hedge_over_display" in ep.flags


def test_hedge_over_display_without_trades_is_unknown_and_excluded_from_pnl():
    h = H()
    _filled(h, bq=2.0)
    h.at(6000)
    ep = h.eng.episodes[M]
    assert ep.bn_pos == -3.0 and "hedge_price_unknown" in ep.flags
    _close(h)
    assert h.episodes[0]["pnl_excluded"] is True
    assert h.eng.totals.excluded_unknown == 1 and h.eng.totals.pnl == 0.0


def test_hedge_without_quote_is_retried():
    h = H()
    h.start(bids=[(99.0, 0.0)])
    h.trade(1000, "SELL", 94.0, 3.0)
    h.md.clear_bn_quotes(BN)
    h.at(2000)                     # 気配が無い → 1 秒後にもう一度頼む
    assert h.eng.episodes[M].bn_pos == 0 and "hedge_retried" in h.eng.episodes[M].flags
    h.bn(2500, 96.0)
    h.at(4000)                     # 3000 にもう一度頼み、4000 に約定
    assert h.eng.episodes[M].bn_pos == -3.0


# ---- 出口


def _filled(h: H, qty: float = 3.0, bq: float = 100.0):
    h.start(bids=[(99.0, 0.0)])
    h.trade(1000, "SELL", 94.0, qty)          # 95.00 で qty 枚買い
    h.bn(1500, 96.0, bid=95.9, ask=96.1, bq=bq)
    h.at(2000)                                # 95.9 で売り (ヘッジ)


def _close(h: H):
    h.bn(6100, 98.0)
    h.book(6200, [(97.0, 5.0)], [(99.0, 0.0001)])
    h.at(10_500)
    h.trade(10_600, "BUY", 98.5, 3.0)
    h.bn(11_000, 98.0, bid=97.99, ask=98.01)
    h.at(11_600)


def test_exit_limit_at_reference_then_unwind_and_episode_pnl():
    h = H()
    _filled(h)
    h.bn(4000, 98.004)
    h.book(4100, [(97.0, 5.0)], [(99.0, 0.0001)])
    h.at(5500)
    o = h.orders()[EXIT]
    assert o["side"] == SELL and o["price"] == 98.01 and o["qty"] == 3.0   # 98.004 を切り上げ
    h.trade(6000, "BUY", 98.02, 3.0)
    assert h.eng.episodes[M].pdx_pos == 0.0
    h.bn(6500, 98.0, bid=97.99, ask=98.01)
    h.at(7000)                                # 約定 (6000) の 1 秒後にヘッジを解く (98.01 で 3 枚買い戻し)
    assert M not in h.eng.episodes and len(h.episodes) == 1
    rec = h.episodes[0]
    pdx = 3 * (98.01 - 95.0)
    bn = 3 * (95.9 - 98.01)
    fees = 3 * 95.0 * 0.00005 + 3 * 98.01 * 0.00005 + 3 * 95.9 * 0.0005 + 3 * 98.01 * 0.0005
    assert rec["pnl"] == pytest.approx(pdx + bn - fees)
    assert rec["side"] == "buy" and rec["exit_qty"] == 3.0 and rec["hold_sec"] == pytest.approx(6.0)
    h.bn(9000, 100.0)
    h.at(10_600)
    assert ENTRY_BUY in h.orders()           # 閉じ終わったら、次の格子でまた入口を置く


def test_exit_fill_fraction_applies():
    h = H(cfg(exit_fill_fraction=0.5))
    _filled(h)
    h.bn(4000, 98.0)
    h.book(4100, [(97.0, 5.0)], [(99.0, 1.0)])
    h.at(5500)
    h.trade(6000, "BUY", 98.5, 3.0)
    assert h.eng.episodes[M].pdx_pos == pytest.approx(1.5)


def test_exit_post_only_rejected_when_it_would_cross():
    h = H()
    _filled(h)
    h.bn(4000, 98.0)
    h.book(4100, [(98.5, 1.0)], [(99.0, 1.0)])    # 買いの最良 98.5 ≥ 売りの 98.00 → 即約定する値段
    h.at(5500)
    assert EXIT not in h.orders()
    assert h.broker.counters.get("post_only_rejects") == 1
    h.book(9000, [(97.0, 1.0)], [(99.0, 1.0)])
    h.at(10_500)
    assert h.orders()[EXIT]["price"] == 98.0


def test_exit_fill_after_episode_closed_is_reported_not_counted():
    from tbf.pdxgap.broker import Fill

    h = H()
    _filled(h)
    _close(h)
    assert M not in h.eng.episodes
    # 閉じたあとに届いた出口の約定 (持ち高が無い): 損益には入れず、数と額を残す
    h.eng.on_fill(Fill(M, EXIT, SELL, 1.0, 98.5, 0.00005, T0 + 10_700, late=True))
    t = h.eng.totals
    assert (t.orphan_fills, t.orphan_fill_usd, t.late_fills) == (1, pytest.approx(98.5), 1)
    assert M not in h.eng.episodes and t.episodes == 1


def test_remaining_checkpoints_and_max_hold_keep():
    h = H(cfg(remain_checkpoints_min=(15.0,), max_hold_hours=1.0))
    _filled(h)
    h.bn(899_000, 100.0)
    h.at(15 * 60_000 + 1000)
    ep = h.eng.episodes[M]
    assert ep.remain == {"15": 3.0}
    h.bn(3_600_000, 100.0)
    h.at(3_601_000)
    assert "max_hold" in ep.flags and M in h.eng.episodes   # keep: 印を付けて持ち続ける


def test_max_hold_market_sweeps_book_with_taker_fee():
    h = H(cfg(max_hold_hours=1.0, after_max_hold="market"))
    _filled(h)
    h.bn(3_599_000, 97.0)
    h.book(3_599_500, [(96.0, 1.0), (95.5, 5.0)], [(98.0, 1.0)])
    h.at(3_601_500)                           # 最初の約定 (t=1000) から 1 時間 + 500ms で板を食う
    take = [f for f in h.fills if f["role"] == "take"][0]
    assert take["qty"] == 3.0 and take["px"] == pytest.approx((96.0 + 2 * 95.5) / 3) and take["fee_rate"] == 0.00045


# ---- 費用 (資金調達)


def test_paradex_funding_index():
    h = H()
    h.eng.on_pdx_funding(M, 10.0)
    _filled(h)
    ep = h.eng.episodes[M]
    assert ep.last_pidx == 10.0
    h.eng.on_pdx_funding(M, 10.5)             # 買い 3 枚は index が 0.5 上がると 1.5 払う
    assert ep.funding_pdx == pytest.approx(-1.5)


def test_binance_funding_uses_previous_poll_rate_and_mark():
    h = H()
    _filled(h)
    ep = h.eng.episodes[M]
    nft = T0 + 3_600_000
    h.eng.on_bn_premium([{"symbol": BN, "markPrice": "96", "lastFundingRate": "0.0002", "nextFundingTime": nft}], T0 + 3_550_000)
    # 精算の後に取った行 (率は次の回のもの) では精算しない。前の行の率 0.0002・mark 96・売り 3 枚で受け取る
    h.eng.on_bn_premium([{"symbol": BN, "markPrice": "97", "lastFundingRate": "-0.0009", "nextFundingTime": nft + 8 * 3_600_000}], T0 + 3_610_000)
    assert ep.funding_bn == pytest.approx(3 * 96 * 0.0002)
    assert ep.bn_funding_unknown == 0


def test_binance_funding_after_downtime_counts_unknown_settlements():
    h = H()
    _filled(h)
    ep = h.eng.episodes[M]
    h.md.bn_funding_interval[BN] = 8 * 3_600_000
    nft = T0 + 3_600_000
    h.eng.on_bn_premium([{"symbol": BN, "markPrice": "96", "lastFundingRate": "0.0002", "nextFundingTime": nft}], T0 + 3_550_000)
    # 止まっていて、次に取れたのは 3 回あと: 率が分からない精算を 3 回と数える (損益には入れない)
    h.eng.on_bn_premium([{"symbol": BN, "markPrice": "97", "lastFundingRate": "0.0001", "nextFundingTime": nft + 3 * 8 * 3_600_000}], T0 + 20 * 3_600_000)
    assert ep.funding_bn == 0.0 and ep.bn_funding_unknown == 3 and "bn_funding_rate_unknown" in ep.flags


# ---- 再起動と記録


def test_restart_restores_position_and_reissues_dropped_hedge(tmp_path):
    store = StateStore(tmp_path / "state.json")
    h = H(store=store)
    h.start(bids=[(99.0, 0.0)])
    h.trade(1000, "SELL", 94.0, 3.0)          # ヘッジは 2000 に約定するはずが、その前に落ちる
    saved = store.load()
    assert saved["episodes"][M]["pdx_pos"] == 3.0 and saved["episodes"][M]["bn_pending"] == -3.0

    h2 = H()
    h2.sched.now = T0 + 1500
    h2.bn(1500, 96.0, bid=95.9, ask=96.1)
    h2.eng.restore(saved)
    ep = h2.eng.episodes[M]
    assert "restart_pending_hedge_dropped" in ep.flags and ep.bn_pending == -3.0   # 出し直した
    h2.eng.start(T0 + 1500)
    h2.at(2600)
    assert ep.bn_pos == -3.0 and ep.cash == pytest.approx(-3 * 95.0 + 3 * 95.9)
    h2.bn(4000, 98.0)
    h2.book(4100, [(97.0, 1.0)], [(99.0, 0.0)])
    h2.at(5600)
    assert h2.orders()[EXIT]["qty"] == 3.0


def test_crash_between_state_and_episode_log_does_not_double_count(tmp_path):
    store = StateStore(tmp_path / "state.json")
    h = H(store=store)
    # 状態を書いたあと、episodes.jsonl に足す前に落ちる
    real = store.append_episode
    h.eng.on_episode = lambda r: (_ for _ in ()).throw(RuntimeError("crash"))
    _filled(h)
    with pytest.raises(RuntimeError):
        _close(h)
    saved = store.load()
    assert saved["outbox"] and M not in saved["episodes"] and saved["totals"]["episodes"] == 1
    # 次の起動: outbox を足し直す
    h2 = H(store=store)
    h2.eng.restore(saved)
    assert len(read_jsonl(store.episodes_path)) == 1 and store.load()["outbox"] == []
    # もう一度起動しても二重に足さない。足したあと状態を書く前に落ちた場合 (outbox が残っている) も同じ
    store.save({**store.load(), "outbox": saved["outbox"]})
    h3 = H(store=store)
    h3.eng.restore(store.load())
    assert len(read_jsonl(store.episodes_path)) == 1
    # report も ID で重複を除く
    real(saved["outbox"][0])
    assert len(read_jsonl(store.episodes_path)) == 2 and len(read_episodes(store)) == 1


def test_restored_open_episode_already_logged_is_dropped(tmp_path):
    store = StateStore(tmp_path / "state.json")
    h = H(store=store)
    _filled(h)
    saved = store.load()
    store.append_episode({"id": saved["episodes"][M]["id"], "market": M})
    h2 = H(store=store)
    h2.eng.restore(saved)
    assert M not in h2.eng.episodes


def test_state_files_and_report(tmp_path):
    store = StateStore(tmp_path / "s" / "state.json")
    h = H(store=store)
    _filled(h)
    _close(h)
    rows = read_jsonl(store.episodes_path)
    assert len(rows) == 1 and rows[0]["market"] == M
    assert store.load()["totals"]["episodes"] == 1
    h.eng.on_trades_down([M], T0 + 20_000)
    h.eng.on_trades_up([M], T0 + 25_000)
    store.append_gap(h.gaps[0])
    text = build_report(store, now=(T0 + 30_000) / 1000)
    assert "閉じ終わった取得: 1 件" in text and "閉じていない取得: 0 件" in text
    assert "遅れて届いた約定" in text and "約定のチャンネルの欠損: 1 区間" in text


def test_state_lock_refuses_second_process(tmp_path):
    a = StateStore(tmp_path / "state.json")
    a.lock()
    with pytest.raises(SystemExit):
        StateStore(tmp_path / "state.json").lock()


# ---- 設定・live・見張り・受信


def test_live_mode_is_refused():
    with pytest.raises(ValueError, match="live"):
        make_broker(Config(mode="live"), MarketData(), Scheduler())
    with pytest.raises(NotImplementedError):
        LiveBroker()


def test_config_template_loads_and_rejects_unknown_keys():
    c = load_config("gap-paradex.toml")
    assert c.mode == "paper" and c.gap_pct == 0.05 and c.paper == PaperParams(500, 1000)
    assert (c.fees.pdx_maker, c.fees.pdx_taker, c.fees.bn_taker) == (0.00005, 0.00045, 0.0005)
    with pytest.raises(ValueError, match="知らない"):
        from_dict({"fill_fraction": 0.5})
    with pytest.raises(ValueError):
        from_dict({"fees": {"pdx_maker": 0.05}})


def test_config_command_without_network():
    from tbf.pdxgap.__main__ import main

    assert asyncio.run(main(["config", "--config", "gap-paradex.toml"])) == 0


def test_callback_errors_are_fatal_not_reconnects():
    def boom(*a):
        raise KeyError("x")

    with pytest.raises(FeedFatal):
        _call(boom, 1)


def test_metrics_render():
    h = H()
    _filled(h)
    text = metrics.render(h.eng, [FeedStatus("paradex0", connected=True, last_msg=1.0)], now=lambda: (T0 + 3000) / 1000)
    assert 'pdxgap_up{mode="paper",broker="paper"} 1' in text
    assert 'pdxgap_position{market="XYZ-USD-PERP",venue="paradex"} 3.0' in text
    assert "pdxgap_open_episodes 1" in text


def test_feed_helpers():
    raw = json.dumps({"stream": "btcusdt@bookTicker", "data": {"b": "1", "B": "2", "a": "3", "A": "4"}})
    assert bn_stream_symbol(raw) == "BTCUSDT"
    md = MarketData()
    md.set_bn_quote_raw("BTCUSDT", 5, raw)
    q = md.bn_quote("BTCUSDT")
    assert (q.bid, q.bid_qty, q.ask, q.ask_qty, q.t) == (1.0, 2.0, 3.0, 4.0, 5)
    assert md.bn_quote_at("BTCUSDT", 4) is None and md.bn_quote_at("BTCUSDT", 5).bid == 1.0
    assert [len(c) for c in split_channels([f"M{i}-USD-PERP" for i in range(72)])] == [200, 88]


def test_unchanged_quotes_are_not_resent():
    h = H()
    h.start(bids=[(99.0, 0.0), (95.0, 2.0)])
    h.bn(4500, 100.0)
    h.at(10_600)
    assert h.broker.counters.get("orders_placed") == 2


def test_entry_outside_price_band_is_counted():
    h = H(info=replace(INFO, band=0.03))
    h.start()
    assert h.eng.counters.get("entry_outside_band") == 2


def test_broker_is_paper_by_default():
    assert isinstance(make_broker(Config(), MarketData(), Scheduler()), PaperBroker)
    assert BUY == 1 and SELL == -1


# ---- Grafana 用の数字 (Binance との差) とダッシュボード・常駐


def test_gap_metrics_show_distance_from_binance_without_fills():
    h = H()
    h.start(bids=[(99.0, 1.0)], asks=[(101.5, 1.0)])
    h.trade(700, "BUY", 102.0, 0.1)              # 指値に届かない通常約定 (Binance 100 より 200 bps 上)
    text = metrics.render(h.eng, [], now=lambda: (T0 + 800) / 1000)
    assert 'pdxgap_market_gap_bps{market="XYZ-USD-PERP",kind="best_bid"} -100.0' in text
    assert 'pdxgap_market_gap_bps{market="XYZ-USD-PERP",kind="best_ask"} 150.0' in text
    assert 'pdxgap_market_gap_bps{market="XYZ-USD-PERP",kind="last_trade"} 200.0' in text
    assert 'pdxgap_market_gap_max_bps{market="XYZ-USD-PERP",dir="up"} 200.0' in text
    assert 'pdxgap_market_gap_max_bps{market="XYZ-USD-PERP",dir="down"} 150.0' in text
    # 買い 95.00 まで最良買い 99 から 421 bps、売り 105.00 まで最良売り 101.5 から 345 bps
    assert 'pdxgap_order_distance_bps{market="XYZ-USD-PERP",side="buy"} 421.05' in text
    assert 'pdxgap_order_distance_bps{market="XYZ-USD-PERP",side="sell"} 344.83' in text
    assert 'gap_paper_order_distance_bps{mode="paper",bot="gap-paradex",symbol="XYZ",side="buy"} 421.05' in text
    assert 'gap_paper_order_distance_bps{mode="paper",bot="gap-paradex",symbol="XYZ",side="sell"} 344.83' in text
    assert 'gap_paper_order_distance_bps{' not in _paper_metrics(h, 12000)  # 古い基準値
    # 1 分たつと最大は窓から抜ける (格子で取り直した分だけ残る)
    h.bn(60_000, 100.0)
    h.at(70_000)
    later = metrics.render(h.eng, [], now=lambda: (T0 + 70_000) / 1000)
    assert 'dir="up"} 200.0' not in later and 'kind="last_trade"' not in later


def test_order_distance_ignores_excluded_markets_and_exit_orders():
    h = H(cfg(exclude=(M,)))
    h.start()
    h.trade(700, "BUY", 5000.0, 0.1)  # 除外した銘柄の極端な価格差は診断用に残る
    text = metrics.render(h.eng, [], now=lambda: (T0 + 800) / 1000)
    assert 'pdxgap_market_gap_max_bps{market="XYZ-USD-PERP",dir="up"} 490000.0' in text
    assert "pdxgap_order_distance_bps{" not in text
    assert "gap_paper_order_distance_bps{" not in text

    h = H()
    _filled(h)
    h.bn(4000, 98.0)
    h.book(4100, [(97.0, 5.0)], [(99.0, 1.0)])
    now = h.at(5500)
    assert EXIT in h.orders()
    assert not h.eng.order_distances(now)
    assert "gap_paper_order_distance_bps{" not in _paper_metrics(h, 5500)


def test_dashboard_and_alerts_use_existing_metrics():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    d = json.loads((root / "deploy/monitoring/grafana/dashboards/pdxgap.json").read_text())
    assert len({p["id"] for p in d["panels"]}) == len(d["panels"])
    exprs = [t["expr"] for p in d["panels"] for t in p.get("targets", [])]
    exprs.append((root / "deploy/monitoring/prometheus/alerts.yml").read_text())
    names = {n for e in exprs for n in re.findall(r"pdxgap_[a-z0-9_]+", e)}
    src = (root / "tbf/pdxgap/metrics.py").read_text()
    assert len(names) > 10 and all(f'"{n}"' in src for n in names), names
    # できごとの名前もいま数えているもの
    events = {e for x in exprs for e in re.findall(r"(?:broker|engine)_[a-z_]+", x)}
    code = (root / "tbf/pdxgap/broker.py").read_text() + (root / "tbf/pdxgap/strategy.py").read_text()
    assert events and all(f'"{e.split("_", 1)[1]}"' in code for e in events), events


def test_service_uses_venv_python():
    from pathlib import Path

    unit = (Path(__file__).resolve().parent.parent / "deploy/services/gap-paradex.service").read_text()
    # websockets は venv にしか入っていない (/usr/bin/python3 では import できない)
    assert "ExecStart=/opt/trade-bot-venv/bin/python -m tbf.pdxgap run" in unit
    assert "# tbf-metrics-port: 8792" in unit and "Environment=PDXGAP_METRICS_PORT=8792" in unit


def _paper_metrics(h, dt, **feed):
    stamp = (T0 + dt) / 1000
    status = FeedStatus("paradex0", **{"connected": True, "last_msg": stamp, **feed})
    return metrics.render(h.eng, [status], now=lambda: stamp)


def test_paper_bot_adopts_legacy_positions_and_pnl_without_recounting(tmp_path):
    store = StateStore(tmp_path / "state.json")
    h = H()
    _filled(h)
    old = h.eng.snapshot()
    old.pop("paper_account")
    old["totals"].update(pnl=40.0, episodes=2, excluded_unknown=1)
    store.save(old)
    previous = H()
    _filled(previous)
    _close(previous)
    store.append_episode({**previous.episodes[0], "id": "already-counted", "pnl": 40})
    store.append_fill({"episode": "already-counted", "qty": 2})
    before = [p.read_bytes() for p in (store.episodes_path, store.fills_path)]
    resumed = H(store=store)
    resumed.sched.now = T0 + 2500
    resumed.eng.restore(store.load())
    assert resumed.eng.totals.pnl == 40
    assert resumed.eng.episodes[M].bn_pos == -3
    assert resumed.eng.account.equity is None  # 再起動直後は気配待ち
    resumed.eng.start(T0 + 2500)
    resumed.eng.on_pdx_frame({"tid": sbe.SUMMARY, "m": M, "mark": 97}, T0 + 2600)
    resumed.bn(2700, 96, bid=95.9, ask=96.1)
    resumed.at(5000)
    assert [p.read_bytes() for p in (store.episodes_path, store.fills_path)] == before
    ep = resumed.eng.episodes[M]
    expected = 3 * (97 - 95 + 95.9 - 96) - ep.fees
    account = resumed.eng.account
    assert account.capital == 1000 and account.equity == pytest.approx(1040 + expected)
    text = _paper_metrics(resumed, 5100)
    labels = '{mode="paper",bot="gap-paradex"}'
    assert f"tbf_bot_capital_usd{labels} 1000.0" in text
    assert f"tbf_bot_equity_usd{labels} {account.equity}" in text
    assert f"tbf_bot_return_ratio{labels} {account.equity / 1000 - 1}" in text
    assert 'tbf_bot_info{mode="paper",bot="gap-paradex",description=' in text
    assert text.count('\ntbf_bot_position_qty{') == 1 and 'mode="live"' not in text
    assert 'pdxgap_excluded_episodes_total 1' in text
    assert f"gap_paper_excluded{labels} 1" in text
    assert f"gap_paper_realized_usd{labels} 40" in text
    assert text.count("\ngap_paper_position_qty{") == 2
    _close(resumed)
    assert len(read_episodes(store)) == 2
    assert account.equity == pytest.approx(1040 + read_episodes(store)[-1]["pnl"])
    assert account.unrealized == 0
    assert "paper 口座" in build_report(store, now=(T0 + 13000) / 1000)


def test_paper_drawdown_survives_restart_and_missing_marks_do_not_change_peak():
    h = H()
    _filled(h)
    h.eng.on_pdx_frame({"tid": sbe.SUMMARY, "m": M, "mark": 99.0}, T0 + 2200)
    h.at(5000)
    account = h.eng.account
    peak = account.equity
    assert peak == account.peak and peak > 1000
    h.eng.on_pdx_frame({"tid": sbe.SUMMARY, "m": M, "mark": 94.0}, T0 + 5200)
    h.at(10000)
    assert account.equity == pytest.approx(peak - 15)
    assert account.max_dd == pytest.approx(15 / peak)
    assert 'tbf_bot_drawdown_ratio{mode="paper",bot="gap-paradex"}' in _paper_metrics(h, 10100)
    h.at(15000)  # Binance の気配が古い
    assert account.equity is None
    text = _paper_metrics(h, 15100)
    assert 'pdxgap_equity_available{mode="paper",bot="gap-paradex"} 0' in text
    for name in ("tbf_bot_equity_usd", "tbf_bot_drawdown_ratio", "tbf_bot_return_ratio", "pdxgap_open_pnl_usd"):
        assert name not in text
    h2 = H()
    h2.sched.now = T0 + 16000
    h2.eng.restore(h.eng.snapshot())
    restored = h2.eng.account
    assert restored.started_ms == account.started_ms and restored.peak == peak
    assert restored.max_dd == account.max_dd and restored.equity is None
    h2.eng.start(T0 + 16000)
    h2.md.mark_times[M] = T0 - 121000
    h2.bn(18000, 96)
    h2.at(20000)
    assert restored.equity is None  # Paradex のマークが古い
    h2.eng.on_pdx_frame({"tid": sbe.SUMMARY, "m": M, "mark": 101}, T0 + 20200)
    h2.at(25000)
    assert restored.peak > peak and restored.max_dd == account.max_dd


def test_paper_unknown_hedge_is_not_valued_even_with_current_prices():
    h = H()
    h.md.mark_times[M] = T0
    _filled(h, bq=2.0)
    h.at(6000)
    assert h.eng.episodes[M].hedge_unknown_qty > 0
    text = _paper_metrics(h, 6000)
    assert h.eng.account.equity == 1000 and 'gap_paper_left_out{mode="paper",bot="gap-paradex"} 1' in text
    _close(h)
    assert h.eng.account.equity == 1000 and h.eng.totals.excluded_unknown == 1


def test_paper_feed_health_and_errors_are_not_hardcoded():
    h = H()
    h.start()
    labels = '{mode="paper",bot="gap-paradex"}'
    h.eng.counters.add("rest_errors")
    text = _paper_metrics(h, 600, decode_errors=2)
    assert f"tbf_bot_running{labels} 1" in text and f"tbf_bot_errors_1h{labels} 3" in text
    assert f"tbf_bot_running{labels} 0" in _paper_metrics(h, 700, connected=False, decode_errors=2)
    assert f"tbf_bot_errors_1h{labels} 0" in _paper_metrics(h, 3600600, decode_errors=2)
    assert 'tbf_bot_equity_usd' not in _paper_metrics(h, 3600600, decode_errors=2)


def test_account_requires_all_positions_to_be_priced_and_ignores_bad_quotes():
    from dataclasses import replace

    h = H()
    h.md.mark_times[M] = T0
    _filled(h)
    assert h.eng.account.equity is not None
    other = replace(INFO, pdx="ABC-USD-PERP", bn="ABCUSDT")
    h.eng.set_markets([INFO, other])
    h.eng.episodes[other.pdx] = replace(h.eng.episodes[M], market=other.pdx)
    h.md.marks[other.pdx] = 100
    h.md.mark_times[other.pdx] = T0
    h.md.set_bn_quote_raw(other.bn, T0 + 2100, '{"data":{}}')
    h.at(5000)
    assert h.eng.account.equity is None
    text = _paper_metrics(h, 5100)
    assert text.count('\npdxgap_unrealized_pnl_usd{') == 1
    assert "tbf_bot_equity_usd" not in text
    h.md.set_bn_quote(other.bn, T0 + 5300, 95.9, 100, 96.1, 100)
    h.at(10000)
    assert h.eng.account.equity == pytest.approx(1000 + 2 * h.eng.unrealized(h.eng.episodes[M]))


def test_a_delisted_holding_is_left_out_instead_of_blanking_the_account():
    from dataclasses import replace

    h = H()
    h.md.mark_times[M] = T0
    _filled(h)
    value = h.eng.account.equity
    other = replace(INFO, pdx="GONE-USD-PERP", bn="GONEUSDT")
    h.eng.set_markets([INFO, other])
    h.eng.episodes[other.pdx] = replace(h.eng.episodes[M], market=other.pdx)
    h.at(5000)
    assert h.eng.account.equity is None and not h.eng.gone  # 一覧にある間は、値段を待つ
    h.eng.set_markets([INFO])
    assert h.eng.gone == {other.pdx} and other.pdx in h.eng.markets
    h.bn(9900, 96)
    h.at(10000)
    assert h.eng.account.equity == pytest.approx(1000 + h.eng.unrealized(h.eng.episodes[M])) and value is not None
    assert 'gap_paper_left_out{mode="paper",bot="gap-paradex"} 1' in _paper_metrics(h, 10000)
    h.eng.set_markets([INFO, other])  # 一覧に戻ったら、また評価する
    assert not h.eng.gone


def test_each_position_has_its_open_pnl_and_closed_ones_survive_a_restart(tmp_path):
    import re

    def series(text, name):
        got = [ln for ln in text.splitlines() if ln.startswith(name + "{")]
        return [(dict(re.findall(r'(\w+)="([^"]*)"', ln)), float(ln.rsplit(" ", 1)[1])) for ln in got]

    store = StateStore(tmp_path / "state.json")
    h = H(store=store)
    h.md.mark_times[M] = T0
    _filled(h)
    text = _paper_metrics(h, 2100)
    ep = h.eng.episodes[M]
    ((lab, at),) = series(text, "tbf_bot_position_opened_timestamp_seconds")
    assert (lab["instrument"], lab["side"], lab["entry"], at) == (M, "long", "95", ep.t1 / 1000)
    assert series(text, "tbf_bot_position_unrealized_usd")[0][1] == pytest.approx(h.eng.unrealized(ep), abs=1e-6)
    assert series(text, "tbf_trade_closed_timestamp_seconds") == []
    _close(h)
    text = _paper_metrics(h, 12000)
    ((lab, at),) = series(text, "tbf_trade_closed_timestamp_seconds")
    (rec,) = read_episodes(store)
    assert at == rec["closed_at"] / 1000 and lab["opened_ms"] == str(rec["t1"]) and lab["excluded"] == "no"
    assert (lab["entry"], lab["exit"]) == ("95", "98") and float(lab["pnl"]) == pytest.approx(rec["pnl"])
    assert series(text, "tbf_bot_position_opened_timestamp_seconds") == []
    again = H(store=store)  # 起動時に cmd_run がするのと同じ
    again.eng.history.extend(read_episodes(store))
    again.eng.restore(store.load())
    assert series(_paper_metrics(again, 13000), "tbf_trade_closed_timestamp_seconds") == [(lab, at)]


def test_remaining_gap_uses_the_price_we_could_really_close_at():
    h = H()
    _filled(h)                                     # 95.00 で買い。Binance は 96
    ep = h.eng.episodes[M]
    h.bn(3000, 100.0)
    h.md.marks[M] = 99.8
    h.book(3100, [(97.0, 5.0)], [(99.0, 1.0)])
    bid = h.md.books[M].best_bid()
    assert h.eng.remaining_gap(ep, T0 + 3200) == pytest.approx({"mark": 0.002, "book": 1 - bid / 100})
    assert bid < 99.8 and f'market="{M}",basis="book"}} {round(1 - bid / 100, 6)}' in _paper_metrics(h, 3200)
    ep.pdx_pos = -3.0                              # 売り持ちは最良売りで買い戻す。Binance より上なら残っている
    ask = h.md.books[M].best_ask()
    assert h.eng.remaining_gap(ep, T0 + 3200) == pytest.approx({"mark": -0.002, "book": ask / 100 - 1})
    assert h.eng.remaining_gap(ep, T0 + 200_000) == {}   # 基準が古い
