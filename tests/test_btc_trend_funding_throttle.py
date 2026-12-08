"""btc_trend_funding_throttle: 先物の Donchian 順張り (ロング / ショート)。ファンディングが自分の向きに過熱していたら量を絞る"""

import importlib

from tbf.backtest.engine import backtest
from tbf.core.types import HOUR, Candle, FundingPoint
from tbf.registry import load_bot

BOT_ID = "btc_trend_funding_throttle"
BAR = 4 * HOUR
T0 = 1_767_225_600_000  # 2026-01-01
mod = importlib.import_module(f"bots.{BOT_ID}.bot")
LO, HI, FLOOR = 20.0, 50.0, 0.25


def bars(closes):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Candle(T0 + i * BAR, prev, max(prev, c), min(prev, c), c))
        prev = c
    return out


def funding_at(apr: float, n_bars: int):
    """毎時、年率 apr % のファンディング"""
    rate = apr / 100 / (24 * 365)
    return [FundingPoint(T0 + h * HOUR, rate, 0.0) for h in range(n_bars * 4 + 4)]


def test_bot_is_paper_only_hyperliquid_perp():
    bot = load_bot(BOT_ID)
    assert bot.deploy == ("paper",)
    inst = bot.instruments[bot.primary]
    assert inst.kind == "perp" and inst.venue == "hyperliquid" and inst.symbol == "BTC"
    assert bot.timeframe == "4h"  # Hyperliquid の 1h 足は約 208 日しか遡れない
    p = bot.params
    assert p["exit_n"] < p["entry_n"] and bot.lookback > max(p["entry_n"], p["vol_window"])
    assert p["throttle"] == 1 and p["throttle_lo"] < p["throttle_hi"] and 0 < p["throttle_floor"] < 1
    assert p["max_weight"] <= bot.leverage


def test_throttle_mult_is_linear_between_thresholds():
    m = lambda apr, d: mod.throttle_mult(apr, d, LO, HI, FLOOR)  # noqa: E731
    assert m(None, 1) == 1.0  # ファンディングが無いときは絞らない
    assert m(10.0, 1) == 1.0 and m(LO, 1) == 1.0
    assert m(HI, 1) == FLOOR and m(200.0, 1) == FLOOR
    assert abs(m(35.0, 1) - (1 - (1 - FLOOR) / 2)) < 1e-12  # 中間で半分だけ絞る


def test_throttle_looks_at_funding_in_our_direction():
    m = lambda apr, d: mod.throttle_mult(apr, d, LO, HI, FLOOR)  # noqa: E731
    # ロングはプラスの過熱で絞り、マイナスでは絞らない。ショートはその逆
    assert m(60.0, 1) == FLOOR and m(-60.0, 1) == 1.0
    assert m(-60.0, -1) == FLOOR and m(60.0, -1) == 1.0
    assert m(60.0, 0) == 1.0
    for apr in (-100.0, -35.0, 0.0, 35.0, 100.0):
        for d in (1, -1):
            assert FLOOR <= m(apr, d) <= 1.0  # 倍率は向きを変えない (0 や負にならない)


def _short_entry_qty(params, apr):
    flat = [100.0 + 0.5 * (i % 2) for i in range(220)]
    down = [97.0 - i for i in range(5)]  # 120 本安値 (100.0) を下抜け
    cs = bars(flat + down)
    bot = load_bot(BOT_ID).with_params(**params)
    r = backtest(bot, {"perp": cs}, {"perp": funding_at(apr, len(cs))})
    opens = [f for f in r.fills if not f.reduce]
    assert opens and all(f.side == "sell" for f in opens)  # 下抜けではショートに入る
    return opens[0].qty


def test_short_is_throttled_when_funding_is_very_negative_but_not_flipped():
    on = _short_entry_qty({"throttle": 1}, -80.0)
    off = _short_entry_qty({"throttle": 0}, -80.0)
    assert abs(on / off - FLOOR) < 1e-6
    # プラスのファンディング (ロングが混んでいる) ではショートは絞らない
    assert abs(_short_entry_qty({"throttle": 1}, 80.0) - off) < 1e-9
