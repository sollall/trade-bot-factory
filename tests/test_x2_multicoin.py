"""
x2_multicoin: Hyperliquid 先物 4 銘柄のマーケットメイク (BTC 連動版) と、そのための気配 (Decision.quotes)。

見張るのは次の 4 つ。
  1. 気配の約定の判定 (post-only の拒否 / 突き抜けで約定) がバックテストと paper で同じであること
  2. 戦略: 幅・BTC 連動のずらし・片側の見送り・在庫の上限
  3. 大きさと歯止めが小さいままであること (建玉の上限が資金に収まる、日次の損失で止まる)
  4. 本番 (live) に出ないこと (Hyperliquid 先物の発注は未実装。ビルドと実行時の両方で止まる)
"""

import importlib
import json
import math
from pathlib import Path

import pytest

from scripts import check_bots as build
from tbf import Bot, Context, Decision, Fees, Quote, Risk, perp, spot
from tbf.backtest.engine import backtest
from tbf.core.bot import normalize_quotes, normalize_targets
from tbf.core.portfolio import quote_fills
from tbf.core.types import Candle, Fill, Position
from tbf.registry import load_bot
from tbf.worker.app import App, Settings
from tbf.worker.brokers import LIVE_SUPPORTED
from tbf.worker.db import SqliteDB
from tbf.worker.runner import QUOTES_KEY

ROOT = Path(__file__).resolve().parent.parent
BOT_ID = "x2_multicoin"
mod = importlib.import_module(f"bots.{BOT_ID}.bot")
M5 = 300_000
T0 = 1_767_225_600_000  # 2026-01-01
COINS = ("ETH", "LINK", "AVAX", "SOL")
MAKER = Fees(taker_rate=0.00045, slippage_bps=2.0, maker_rate=0.00015)


def wiggle(n, base=100.0, amp=0.001):
    """終値が base の上下に amp ずつ振れる足 (σ が 0 にならないように)"""
    closes = [base * math.exp(amp * (i % 2)) for i in range(n)]
    return [Candle(T0 + i * M5, closes[i - 1] if i else c, max(c, closes[i - 1] if i else c), min(c, closes[i - 1] if i else c), c) for i, c in enumerate(closes)]


def flat(n, price=50_000.0):
    return [Candle(T0 + i * M5, price, price, price, price) for i in range(n)]


def after(bars, open_=None, high=None, low=None, close=None):
    """bars の次の足を 1 本足す (指定しない値は直前の終値)"""
    c = bars[-1].close
    o = c if open_ is None else open_
    cl = c if close is None else close
    return bars + [Candle(bars[-1].time + M5, o, max(o, cl, high or o), min(o, cl, low or o), cl)]


def ctx_for(bars, state=None, holdings=None, fills=()):
    bot = load_bot(BOT_ID)
    t = bars["BTC"][-1].time + M5
    return Context(
        time=t, bars=bars, funding_history={}, holdings=holdings or {}, weights={}, cash=bot.capital, equity=bot.capital,
        params=bot.params, state=state if state is not None else {}, mode="paper", instruments=dict(bot.instruments),
        primary=bot.primary, leverage=bot.leverage, fills=list(fills),
    )


def market(n=64, btc=None):
    return {**{c: wiggle(n) for c in COINS}, "BTC": btc or flat(n)}


# ---- 1. 気配の約定の判定 ----

def bar(o, h, l, c):
    return Candle(T0, o, h, l, c)


def test_quote_fills_only_when_the_bar_trades_through_the_quote():
    q = Quote(bid=99.0, ask=101.0, notional=40.0, through_bps=0.2)
    assert quote_fills("X", q, bar(100, 100.5, 99.5, 100), T0, MAKER) == ([], 2, 0)  # 届かない
    assert quote_fills("X", q, bar(100, 100.5, 99.0, 100), T0, MAKER)[0] == []  # 触れただけでは約定しない
    assert quote_fills("X", q, bar(100, 100.5, 99.0 * (1 - 0.1e-4), 100), T0, MAKER)[0] == []  # 突き抜けが足りない
    fills, posted, rejected = quote_fills("X", q, bar(100, 100.5, 98.9, 100), T0, MAKER)
    assert (posted, rejected) == (2, 0) and len(fills) == 1
    f = fills[0]
    # 置いた値段でそのまま約定し、数量は 代金 / 指値、手数料はメイカー料率
    assert (f.side, f.price) == ("buy", 99.0) and f.qty == pytest.approx(40 / 99) and f.fee == pytest.approx(40 * 0.00015)


def test_quote_is_rejected_when_the_open_is_already_through_it():
    """post-only: 始値がすでに指値を越えていたら置けない (安値がいくら抜けていても約定なし)"""
    q = Quote(bid=99.0, ask=101.0, notional=40.0)
    assert quote_fills("X", q, bar(98.5, 100, 98.0, 99.5), T0, MAKER) == ([], 2, 1)
    assert quote_fills("X", q, bar(101.0, 102, 100.5, 101.5), T0, MAKER) == ([], 2, 1)


def test_both_sides_can_fill_in_one_bar_and_one_sided_quotes_post_one_order():
    fills, posted, _ = quote_fills("X", Quote(99.0, 101.0, 40.0), bar(100, 101.5, 98.5, 100), T0, MAKER)
    assert [f.side for f in fills] == ["buy", "sell"] and posted == 2
    fills, posted, _ = quote_fills("X", Quote(None, 101.0, 40.0), bar(100, 101.5, 98.5, 100), T0, MAKER)
    assert [f.side for f in fills] == ["sell"] and posted == 1


def test_normalize_quotes_rejects_bad_input_and_leaves_weight_strategies_alone():
    b = Bot(id="b", instruments={"p": perp("ETH"), "s": spot("ETHUSDT")}, timeframe="5m", lookback=1, capital=1, strategy=lambda c: None)
    assert normalize_quotes(b, None) is None and normalize_quotes(b, 0.5) is None and normalize_quotes(b, {"p": 1}) is None
    assert normalize_quotes(b, Decision(quotes={})) == {}
    assert normalize_targets(b, Decision(quotes={"p": Quote(1, 2, 10)})) == (None, None)  # 目標比率は動かさない
    # 値段・代金がおかしい側は落とす。両側とも無ければ気配ごと落とす
    assert normalize_quotes(b, Decision(quotes={"p": Quote(math.nan, 2.0, 10)})) == {"p": Quote(None, 2.0, 10.0, 0.0)}
    assert normalize_quotes(b, Decision(quotes={"p": Quote(1.0, 2.0, 0)})) == {}
    assert normalize_quotes(b, Decision(quotes={"p": Quote(None, -1.0, 10)})) == {}
    for bad in (
        Decision(quotes={"nope": Quote(1, 2, 10)}),
        Decision(quotes={"s": Quote(1, 2, 10)}),  # 現物には出せない
        Decision(quotes={"p": Quote(2, 1, 10)}),  # 逆転
        Decision(weights={"p": 1}, quotes={"p": Quote(1, 2, 10)}),
    ):
        with pytest.raises(ValueError):
            normalize_quotes(b, bad)


# ---- 2. 戦略 ----

def test_sigma_is_the_sample_stdev_of_log_returns():
    closes = [100.0 * math.exp(0.001 * (i % 2)) for i in range(61)]
    assert mod.sigma_of(closes, 60) == pytest.approx(0.001 * math.sqrt(60 / 59))
    assert mod.sigma_of(closes[:60], 60) is None


def test_lead_return_is_measured_against_the_bar_15_minutes_earlier():
    btc = flat(10)
    btc = btc[:-4] + [Candle(c.time, c.open, c.high, c.low, p) for c, p in zip(btc[-4:], (50_000, 50_100, 50_200, 50_300))]
    assert mod.lead_return(btc, 3 * M5) == pytest.approx(math.log(50_300 / 50_000))
    # 途中の足が欠けていたら、それより前で最後に確定していた足を使う
    assert mod.lead_return(btc[:-4] + btc[-3:], 3 * M5) == pytest.approx(math.log(50_300 / 50_000))
    assert mod.lead_return(btc[-2:], 3 * M5) == 0.0 and mod.lead_return([], 3 * M5) == 0.0


def test_quotes_sit_k_sigma_from_a_centre_shifted_by_half_the_btc_move():
    p = load_bot(BOT_ID).params
    s = 0.001
    h = p["k"] * s
    assert mod.quote_prices(100.0, s, 0.0, p) == pytest.approx((100 * (1 - h), 100 * (1 + h)))
    bid, ask = mod.quote_prices(100.0, s, 0.002, p)  # BTC +20bps -> 中心を +10bps
    assert (bid, ask) == pytest.approx((100 * 1.001 * (1 - h), 100 * 1.001 * (1 + h)))
    # ずらす量は幅 h まで。それでも気配は終値から 0.5bps は離す
    bid, ask = mod.quote_prices(100.0, s, 0.05, p)
    assert ask == pytest.approx(100 * (1 + h) * (1 + h)) and bid == pytest.approx(100 * (1 - 0.5e-4))
    bid, ask = mod.quote_prices(100.0, s, -0.05, p)
    assert bid == pytest.approx(100 * (1 - h) * (1 - h)) and ask == pytest.approx(100 * (1 + 0.5e-4))
    assert mod.quote_prices(100.0, 0.0, 0.0, p) is None


def test_quotes_both_sides_for_every_coin_but_never_for_btc():
    d = mod.strategy(ctx_for(market()))
    assert set(d.quotes) == set(COINS)
    for q in d.quotes.values():
        assert q.bid < 100 * math.exp(0.001) < q.ask and q.notional == 40.0 and q.through_bps == 0.2


@pytest.mark.parametrize("move,dropped", [(+0.002, "ask"), (-0.002, "bid")])
def test_the_side_against_btc_is_not_quoted(move, dropped):
    btc = flat(64)
    btc[-1] = Candle(btc[-1].time, 50_000, 50_000, 50_000, 50_000 * math.exp(move))
    d = mod.strategy(ctx_for(market(btc=btc)))
    for q in d.quotes.values():
        assert getattr(q, dropped) is None and getattr(q, "bid" if dropped == "ask" else "ask") is not None
    # 15bps を超えるまでは両側を出す
    btc[-1] = Candle(btc[-1].time, 50_000, 50_000, 50_000, 50_000 * math.exp(math.copysign(0.00149, move)))
    assert all(q.bid and q.ask for q in mod.strategy(ctx_for(market(btc=btc))).quotes.values())


def test_inventory_is_counted_from_quote_fills_and_capped():
    state = {"inv": {"ETH": 4, "SOL": -5}}
    held = {"ETH": Position(1.6, 100.0), "SOL": Position(-2.0, 100.0)}
    d = mod.strategy(ctx_for(market(), state, held, fills=[Fill(T0, "buy", 0.4, 100.0, 0.0, instrument="ETH")]))
    assert state["inv"]["ETH"] == 5
    assert d.quotes["ETH"].bid is None and d.quotes["ETH"].ask is not None  # 買いの上限
    assert d.quotes["SOL"].ask is None and d.quotes["SOL"].bid is not None  # 売りの上限
    assert d.quotes["LINK"].bid and d.quotes["LINK"].ask


def test_inventory_count_restarts_after_a_flatten_and_notional_guard_backs_it_up():
    # 停止の手仕舞いで持ち高が無くなったら、数えていた在庫は 0 に戻す
    state = {"inv": {"ETH": 5}}
    d = mod.strategy(ctx_for(market(), state))
    assert state["inv"]["ETH"] == 0 and d.quotes["ETH"].bid is not None
    # 数え方がずれても、持ち高の評価額が上限の 1.25 倍 (250 USD) を超えた側は出さない
    d = mod.strategy(ctx_for(market(), {"inv": {"ETH": 1}}, {"ETH": Position(2.6, 100.0), "AVAX": Position(-2.6, 100.0)}))
    assert d.quotes["ETH"].bid is None and d.quotes["AVAX"].ask is None


def test_stale_candles_get_no_quote():
    m = market()
    m["LINK"] = m["LINK"][:-1]  # LINK だけ最後の足が届いていない
    assert set(mod.strategy(ctx_for(m)).quotes) == {"ETH", "AVAX", "SOL"}
    m = market()
    m_btc_old = {**m, "BTC": m["BTC"][:-1]}
    ctx = ctx_for(m)
    ctx.bars = m_btc_old  # BTC が古ければ合図が古いので全部見送る
    assert mod.strategy(ctx).quotes == {}


def test_backtest_buys_at_the_bid_as_maker_and_stops_at_the_inventory_cap():
    bot = load_bot(BOT_ID)
    bars = market(64)
    expected_bid = mod.quote_prices(bars["ETH"][-1].close, mod.sigma_of([c.close for c in bars["ETH"]], 60), 0.0, bot.params)[0]
    for _ in range(8):  # ETH だけ毎足 3% 下を付けて戻る。他は動かない
        bars = {a: after(cs, low=cs[-1].close * 0.97) if a == "ETH" else after(cs) for a, cs in bars.items()}
    r = backtest(bot, bars)
    assert {f.instrument for f in r.fills} == {"ETH"} and all(f.side == "buy" for f in r.fills)
    assert len(r.fills) == bot.params["max_inv"] == 5  # 6 回目からは買いを出さない
    first = r.fills[0]
    assert first.price == pytest.approx(expected_bid) and first.qty * first.price == pytest.approx(40.0)
    assert first.fee == pytest.approx(40.0 * 0.00015) and first.time == T0 + 64 * M5
    assert sum(f.qty * f.price for f in r.fills) == pytest.approx(bot.params["max_inv_usd"])
    assert r.limit_maker_fills == 5 and r.limit_fallbacks == 0 and r.halted is None
    assert set(r.final.cash) == {"hyperliquid"} and "BTC" not in r.final.holdings


def test_backtest_earns_the_spread_on_a_round_trip():
    bot = load_bot(BOT_ID)
    bars = market(64)
    bars = {a: after(cs, low=cs[-1].close * 0.97) if a == "SOL" else after(cs) for a, cs in bars.items()}  # 買い
    bars = {a: after(cs, high=cs[-1].close * 1.03) if a == "SOL" else after(cs) for a, cs in bars.items()}  # 売り
    r = backtest(bot, bars)
    buy, sell = r.fills
    assert (buy.side, sell.side) == ("buy", "sell") and sell.reduce and sell.price > buy.price
    assert r.fees == pytest.approx(2 * 40 * 0.00015)
    assert r.metrics.end_equity > bot.capital  # 幅ぶんの利益が手数料を上回る


# ---- 3. 大きさと歯止め ----

def test_size_and_stops_are_small():
    bot = load_bot(BOT_ID)
    p = bot.params
    assert tuple(a for a in bot.instruments if a != "BTC") == COINS == mod.COINS
    assert all(i.venue == "hyperliquid" and i.is_perp for i in bot.instruments.values())
    assert all(bot.instruments[c].fees.maker_rate == 0.00015 and bot.instruments[c].fees.taker_rate == 0.00045 for c in COINS)
    assert bot.timeframe == "5m" and bot.lookback > p["sigma_bars"] + 1
    # 4 銘柄が同じ向きに上限まで積んでも資金に収まる (レバレッジ 1 倍未満) で、合計 1000 USD 以下
    assert bot.capital <= 1000 and p["max_inv_usd"] * len(COINS) <= bot.capital
    assert p["max_inv_usd"] / p["max_inv"] >= 10  # Hyperliquid の最小注文 (10 USD) より大きい
    assert bot.risk.max_daily_loss == 0.06 and bot.risk.daily_loss_resume_hours == 24.0
    assert bot.risk.max_drawdown is None and bot.risk.flatten_on_halt
    # 元の実装 (eth_x2) と同じ戦略パラメータ
    assert (p["k"], p["sigma_bars"], p["btc_lag_bars"], p["btc_beta"], p["btc_skip_bps"], p["through_bps"], p["max_inv"]) == (
        4.0, 60, 3, 0.5, 15.0, 0.2, 5,
    )


def test_backtest_halts_and_flattens_on_the_daily_loss_limit():
    bot = load_bot(BOT_ID)
    bars = market(64)
    for _ in range(6):  # 4 銘柄とも毎足 3% 下を付けて戻る -> 5 回ずつ買って 800 USD のロング
        bars = {a: after(cs, low=cs[-1].close * 0.97) if a != "BTC" else after(cs) for a, cs in bars.items()}
    bars = {a: after(cs, close=cs[-1].close * 0.91) if a != "BTC" else after(cs) for a, cs in bars.items()}  # 9% 急落
    bars = {a: after(cs) for a, cs in bars.items()}
    r = backtest(bot, bars)
    assert r.halted and "daily loss" in r.halted.reason
    assert not r.final.holdings  # 成行で手仕舞い済み
    assert r.metrics.end_equity > bot.capital * 0.9


# ---- 4. paper で動き、本番には出ない ----

class FakeHyperliquid:
    """5 分足を返すだけのマーケット。dip に入れた銘柄は、最後に確定した足が 3% 下を付けている"""

    def __init__(self):
        self.dip = set()

    async def prices(self, symbols):
        return {s: (50_000.0 if s == "BTC" else 100.0) for s in symbols}

    async def recent(self, symbol, timeframe, count, now):
        last = now // M5 * M5 - M5
        if symbol == "BTC":
            return [Candle(last - i * M5, 50_000, 50_000, 50_000, 50_000) for i in range(count - 1, -1, -1)]
        out = []
        for i in range(count - 1, -1, -1):
            t = last - i * M5
            c = 100.0 * math.exp(0.001 * ((t // M5) % 2))
            o = 100.0 * math.exp(0.001 * ((t // M5 - 1) % 2))
            out.append(Candle(t, o, max(o, c), min(o, c) * (0.97 if i == 0 and symbol in self.dip else 1), c))
        return out

    async def history(self, symbol, timeframe, start, end):
        return []

    async def funding(self, symbol, start, end):
        return []


class FakeHttp:
    def __init__(self):
        self.posts = []

    async def request(self, method, url, headers=None, body=None):
        self.posts.append(json.loads(body)["text"])
        return 204, ""


def make_db():
    db = SqliteDB()
    for f in sorted((ROOT / "migrations").glob("*.sql")):
        db.migrate(f.read_text())
    return db


NOW = 1_800_000_000_000 // M5 * M5 + 30_000  # 5 分足が確定した 30 秒後


async def bot_state(db):
    row = (await db.query("SELECT * FROM bot_state WHERE bot_id=?", (BOT_ID,)))[0]
    return row, json.loads(row["strategy_state"]), json.loads(row["portfolio"])


async def test_paper_worker_rests_quotes_for_one_bar_and_fills_them_at_the_quote():
    db, http, hl = make_db(), FakeHttp(), FakeHyperliquid()
    app = App([load_bot(BOT_ID)], Settings(mode="paper", webhook_url="https://hook"), db, http, {"hyperliquid": hl})
    await app.scheduled("* * * * *", NOW)
    _, state, pf = await bot_state(db)
    resting = state[QUOTES_KEY]
    assert resting["bar"] == NOW // M5 * M5 and set(resting["quotes"]) == set(COINS)
    assert not pf["positions"] and not await db.query("SELECT * FROM fills")

    await app.scheduled("* * * * *", NOW + 60_000)  # 同じ足のあいだは何も起きない
    assert not await db.query("SELECT * FROM fills")

    hl.dip = {"ETH"}
    await app.scheduled("* * * * *", NOW + M5)  # 次の足が確定。ETH だけ買い指値を突き抜けた
    fills = await db.query("SELECT * FROM fills")
    assert len(fills) == 1
    f = fills[0]
    bid = resting["quotes"]["ETH"][0]
    assert (f["instrument"], f["side"], f["reason"]) == ("ETH", "buy", "quote")
    assert f["price"] == pytest.approx(bid) and f["qty"] * f["price"] == pytest.approx(40.0) and f["fee"] == pytest.approx(0.006)
    row, state, pf = await bot_state(db)
    assert state["inv"]["ETH"] == 1 and state[QUOTES_KEY]["bar"] == NOW // M5 * M5 + M5  # 次の足の気配に置き換わる
    assert pf["positions"]["ETH"][0] == pytest.approx(40.0 / bid) and row["status"] == "running"
    assert any("x2_multicoin buy" in p and "(quote)" in p for p in http.posts)
    assert not [e for e in await db.query("SELECT * FROM events") if e["level"] == "error"]


async def test_quotes_from_a_skipped_bar_are_dropped_not_filled():
    """cron が足を 1 本飛ばしたら、置いてあった気配は次の次の足では約定させない"""
    db, hl = make_db(), FakeHyperliquid()
    app = App([load_bot(BOT_ID)], Settings(mode="paper"), db, FakeHttp(), {"hyperliquid": hl})
    await app.scheduled("* * * * *", NOW)
    hl.dip = {"ETH"}
    await app.scheduled("* * * * *", NOW + 2 * M5)
    assert not await db.query("SELECT * FROM fills")
    _, state, _ = await bot_state(db)
    assert state[QUOTES_KEY]["bar"] == NOW // M5 * M5 + 2 * M5


async def test_halt_cancels_resting_quotes():
    """止めたら気配も取り消す。同じ足のうちに再開しても、止まっていた間の気配は約定しない"""
    db, hl = make_db(), FakeHyperliquid()
    app = App([load_bot(BOT_ID)], Settings(mode="paper"), db, FakeHttp(), {"hyperliquid": hl})
    await app.scheduled("* * * * *", NOW)
    assert QUOTES_KEY in (await bot_state(db))[1]
    assert (await app.handle("POST", f"https://w/api/bots/{BOT_ID}/halt?flatten=true", {})).status == 200
    assert QUOTES_KEY not in (await bot_state(db))[1]
    assert (await app.handle("POST", f"https://w/api/bots/{BOT_ID}/resume", {})).status == 200
    hl.dip = {"ETH"}
    await app.scheduled("* * * * *", NOW + M5)
    assert not await db.query("SELECT * FROM fills")
    assert QUOTES_KEY in (await bot_state(db))[1]  # 再開後の足から出し直す


def test_bot_is_paper_only_and_the_build_refuses_live():
    bot = load_bot(BOT_ID)
    assert bot.deploy == ("paper",)
    assert ("hyperliquid", "perp") not in LIVE_SUPPORTED
    assert build.live_errors(bot) == [] and build.price_errors(bot) == []
    errors = build.live_errors(bot.with_settings(deploy=("paper", "live")))
    assert len(errors) == len(bot.instruments) and all("live にできません" in e for e in errors)


async def test_live_worker_refuses_to_quote_even_if_the_build_check_is_bypassed():
    db, http = make_db(), FakeHttp()
    live = load_bot(BOT_ID).with_settings(deploy=("live",))
    app = App([live], Settings(mode="live", webhook_url="https://hook"), db, http, {"hyperliquid": FakeHyperliquid()})
    await app.scheduled("* * * * *", NOW)
    await app.scheduled("* * * * *", NOW + M5)
    assert not await db.query("SELECT * FROM fills")
    _, state, pf = await bot_state(db)
    assert QUOTES_KEY not in state and not pf["positions"]
    errors = [e["message"] for e in await db.query("SELECT * FROM events") if e["level"] == "error"]
    assert errors and all("本番発注は未実装" in m for m in errors)
    assert any("本番発注は未実装" in p for p in http.posts)
