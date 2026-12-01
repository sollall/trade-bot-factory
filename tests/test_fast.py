"""高頻度 bot (Bot.interval) と、動かしたままの読み直し (SIGHUP)。ループと読み直しは入口 (tbf.server) が持つ"""

import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

from tbf import Bot, Decision, Fees, Quote, Risk, perp
from tbf.core.types import HOUR, Candle, FundingPoint
from tbf.registry import bot_ids, reload_all
from tbf.server.__main__ import next_slot, reload_bots, run_fast, run_reload, run_schedule, sync_slots, take_due
from tbf.worker.app import App, Settings
from tbf.worker.db import SqliteDB
from tbf.worker.fast import ERROR_NOTIFY_MS, REFRESH_RETRY_MS, Resting

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000_000 // HOUR * HOUR + 30_000  # 足が確定した 30 秒後
CANDLE = NOW // HOUR * HOUR - HOUR


class FakeMarket:
    """取引所 1 つ分。足とファンディングを取りに来た回数を数える"""

    def __init__(self, price=150.0, rate=0.0):
        self.price = price
        self.rate = rate
        self.recent_calls = 0
        self.funding_calls = 0
        self.fail_recent = False
        # 銘柄ごとに値段を変えたいとき (無い銘柄は price)。no_price なら値段が取れない
        self.by_symbol = {}
        self.no_price = False

    async def prices(self, symbols):
        if self.no_price:
            return {}
        return {s: self.by_symbol.get(s, self.price) for s in symbols}

    async def recent(self, symbol, timeframe, count, now):
        self.recent_calls += 1
        if self.fail_recent:
            raise RuntimeError('HTTP 429 {"message":"Public rate limit exceeded"}')
        cur = now // HOUR * HOUR
        return [Candle(cur - i * HOUR, 100, 101, 99, 100 + 60 - i) for i in range(count, 0, -1)]

    async def history(self, symbol, timeframe, start, end):
        return []

    async def funding(self, symbol, start, end):
        self.funding_calls += 1
        t = start // HOUR * HOUR + HOUR
        out = []
        while t <= end:
            out.append(FundingPoint(t, self.rate, 0.0))
            t += HOUR
        return out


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


def fast_bot(strategy=lambda ctx: None, id="fast", **kw):
    base = dict(
        id=id, symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, interval=5,
        risk=Risk(max_drawdown=0.2), strategy=strategy,
    )
    return Bot(**{**base, **kw})


def make_app(bots, db=None, market=None, http=None, mode="paper"):
    m = market or FakeMarket()
    return App(
        bots, Settings(mode=mode, webhook_url="https://hook"), db or make_db(), http or FakeHttp(),
        {"binance": m, "hyperliquid": m}, build="abc",
    )


async def state(db, bot_id):
    row = (await db.query("SELECT * FROM bot_state WHERE bot_id=?", (bot_id,)))[0]
    row["portfolio"] = json.loads(row["portfolio"])
    return row


async def errors(db):
    return [r["message"] for r in await db.query("SELECT * FROM events WHERE level='error' ORDER BY id")]


# ---- Bot の定義 ----


def test_interval_must_be_at_least_one_second():
    """発注 ID が秒単位なので、1 秒未満は ID が重なる"""
    with pytest.raises(ValueError, match="interval"):
        fast_bot(interval=0.5)
    assert fast_bot(interval=1).interval == 1
    plain = Bot(id="plain", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, strategy=lambda ctx: None)
    assert plain.interval is None


async def test_strategy_sees_latest_prices_on_both_paths():
    """ctx.prices / ctx.price は高頻度でも毎分 tick でも入る"""
    seen = {}

    def strat(id):
        def strategy(ctx):
            seen[id] = (ctx.price, dict(ctx.prices))

        return strategy

    slow = Bot(id="slow", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, strategy=strat("slow"))
    app = make_app([fast_bot(strat("fast")), slow], market=FakeMarket(price=123.0))
    await app.scheduled("* * * * *", NOW)
    await app.fast_scheduled(NOW, app.fast_bots)
    assert seen == {"slow": (123.0, {"BTCUSDT": 123.0}), "fast": (123.0, {"BTCUSDT": 123.0})}


# ---- run_fast_bot ----


async def test_candles_are_fetched_once_per_closed_candle_and_one_equity_point_each():
    calls = []
    db, m = make_db(), FakeMarket()
    app = make_app([fast_bot(lambda ctx: calls.append(ctx.time))], db, m)
    for i in range(3):
        await app.fast_scheduled(NOW + i * 5000, app.fast_bots)
    assert m.recent_calls == 1 and len(calls) == 3  # 戦略は毎回、足は 1 回
    assert len(await db.query("SELECT * FROM equity")) == 1
    assert (await state(db, "fast"))["last_candle"] == CANDLE

    await app.fast_scheduled(NOW + HOUR, app.fast_bots)  # 確定足が変わった
    await app.fast_scheduled(NOW + HOUR + 5000, app.fast_bots)
    assert m.recent_calls == 2 and len(calls) == 5
    assert len(await db.query("SELECT * FROM equity")) == 2
    assert (await state(db, "fast"))["last_candle"] == CANDLE + HOUR
    assert not await errors(db)


async def test_targets_are_filled_on_paper():
    db, http = make_db(), FakeHttp()
    app = make_app([fast_bot(lambda ctx: 1)], db, http=http)
    await app.fast_scheduled(NOW, app.fast_bots)
    await app.fast_scheduled(NOW + 5000, app.fast_bots)  # 目標に届いているので出し直さない
    fills = await db.query("SELECT * FROM fills")
    assert len(fills) == 1 and fills[0]["side"] == "buy"
    assert (await state(db, "fast"))["portfolio"]["positions"]["BTCUSDT"][0] > 0
    assert any("fast buy" in p for p in http.posts)


async def test_account_is_written_only_when_state_changes():
    def strategy(ctx):
        if ctx.params["bump"]:
            ctx.state["n"] = ctx.state.get("n", 0) + 1

    db = make_db()
    bot = fast_bot(strategy, params={"bump": False})
    app = make_app([bot], db)
    await app.fast_scheduled(NOW, app.fast_bots)
    v = (await state(db, "fast"))["account_version"]  # 足を取った回の 1 回ぶん
    await app.fast_scheduled(NOW + 5000, app.fast_bots)
    await app.fast_scheduled(NOW + 10_000, app.fast_bots)
    assert (await state(db, "fast"))["account_version"] == v

    bot.params["bump"] = True
    await app.fast_scheduled(NOW + 15_000, app.fast_bots)
    s = await state(db, "fast")
    assert s["account_version"] == v + 1 and json.loads(s["strategy_state"]) == {"n": 1}


# ---- 気配 (Decision.quotes。paper だけ) ----

MAKER = Fees(taker_rate=0.00045, slippage_bps=2.0, maker_rate=0.00015)
# 買い 99 / 売り 101、1 回 100 USD、10bps 突き抜けたら約定 (買いは 98.901 未満、売りは 101.101 超)
Q = Quote(99, 101, 100, 10)


class Quoter:
    """気配を返す戦略。返す中身 (quotes) はテストから差し替える。呼ばれるたびに ctx.fills を残す"""

    def __init__(self, quotes):
        self.quotes = quotes
        self.fills = []
        self.boom = False

    def __call__(self, ctx):
        self.fills.append(list(ctx.fills))
        if self.boom:
            raise RuntimeError("boom")
        if self.quotes is None or not isinstance(self.quotes, dict):
            return self.quotes
        return Decision(quotes=dict(self.quotes))


def quote_app(quotes=None, coins=("BTC",), mode="paper", **kw):
    """(app, db, market, http, 戦略)。値段は 100 から始まる"""
    strat = Quoter({"BTC": Q} if quotes is None else quotes)
    bot = fast_bot(strat, symbol=None, instruments={c: perp(c, fees=MAKER) for c in coins}, **kw)
    db, m, http = make_db(), FakeMarket(price=100.0), FakeHttp()
    return make_app([bot], db, m, http, mode=mode), db, m, http, strat


def resting(app, bot_id="fast"):
    return dict(app.fast_cache[bot_id].resting)


async def run(app, m, i, price=None, **by_symbol):
    """i 回目 (5 秒おき) を回す。price / 銘柄ごとの値段を先に変える"""
    if price is not None:
        m.price = price
    m.by_symbol.update(by_symbol)
    await app.fast_scheduled(NOW + i * 5000, app.fast_bots)


async def test_resting_quote_fills_at_the_limit_price_when_pierced():
    app, db, m, http, strat = quote_app()
    await run(app, m, 0)
    assert resting(app) == {("BTC", "buy"): Resting(99, 100, 10), ("BTC", "sell"): Resting(101, 100, 10)}
    v = (await state(db, "fast"))["account_version"]

    # 触れただけ (10bps 未満の突き抜け) では約定しない。約定も state の変化も無い回は DB に書かない
    await run(app, m, 1, 98.95)
    assert not await db.query("SELECT * FROM fills")
    assert (await state(db, "fast"))["account_version"] == v
    assert len(resting(app)) == 2  # 同じ気配なので置いたまま

    await run(app, m, 2, 98.8)
    (f,) = await db.query("SELECT * FROM fills")
    assert (f["side"], f["price"], f["reason"], f["instrument"]) == ("buy", 99, "quote", "BTC")
    assert f["qty"] == pytest.approx(100 / 99) and f["time"] == NOW + 10_000
    assert f["fee"] == pytest.approx(100 * 0.00015)  # メイカー料率。指値の値段でずれなし
    # 約定はその回の戦略に渡る (それより前の回は空)
    assert [len(x) for x in strat.fills] == [0, 0, 1]
    assert (strat.fills[2][0].side, strat.fills[2][0].price) == ("buy", 99)
    s = await state(db, "fast")
    assert s["account_version"] == v + 1 and s["portfolio"]["positions"]["BTC"] == pytest.approx([100 / 99, 99])
    assert any("fast buy" in p and "(quote)" in p for p in http.posts)
    # 約定した買いは消えた。同じ気配を返しても、いまの値段 (98.8) が指値 (99) を越えているので置き直せない
    assert resting(app) == {("BTC", "sell"): Resting(101, 100, 10)}

    await run(app, m, 3)  # 値段がそのままなら、同じ約定を数え直さない
    assert len(await db.query("SELECT * FROM fills")) == 1
    assert (await state(db, "fast"))["account_version"] == v + 1
    assert not await errors(db)


async def test_post_only_side_is_not_placed_and_never_fills():
    """置く時点で値段が指値を越えている側は置けない。あとで突き抜けても約定しない"""
    app, db, m, _, _ = quote_app({"BTC": Quote(100.5, 102, 100, 0)})
    await run(app, m, 0)  # 値段 100 <= 買い 100.5
    assert resting(app) == {("BTC", "sell"): Resting(102, 100, 0)}
    await run(app, m, 1, 90.0)
    await run(app, m, 2, 90.0)
    assert not await db.query("SELECT * FROM fills")
    assert ("BTC", "buy") not in resting(app)
    # 値段が指値より上に戻れば置ける
    await run(app, m, 3, 101.0)
    assert ("BTC", "buy") in resting(app)


async def test_same_quote_stays_resting_and_a_changed_quote_is_replaced():
    # 同じ気配を返し続ける: 置いたまま (置き直しの post-only 判定は走らない) → 突き抜けたら約定
    app, db, m, _, _ = quote_app()
    await run(app, m, 0)
    await run(app, m, 1, 101.05)  # 売り 101 を越えたが 10bps は抜けていない
    assert ("BTC", "sell") in resting(app)
    await run(app, m, 2, 101.2)
    assert [f["side"] for f in await db.query("SELECT * FROM fills")] == ["sell"]

    # 途中で中身を変える: 取り消して置き直し → いまの値段が指値を越えているので置けない → 約定しない
    for changed in (Quote(99, 101, 200, 10), Quote(99, 101.01, 100, 10), Quote(99, 101, 100, 9)):
        app, db, m, _, strat = quote_app()
        await run(app, m, 0)
        strat.quotes = {"BTC": changed}
        await run(app, m, 1, 101.05)
        assert set(resting(app)) == {("BTC", "buy")}  # 買いは変わっていても、値段より下なので置ける
        await run(app, m, 2, 101.2)
        assert not await db.query("SELECT * FROM fills")


async def test_quotes_not_returned_are_cancelled():
    app, db, m, _, strat = quote_app({"BTC": Q, "ETH": Q}, coins=("BTC", "ETH"))
    await run(app, m, 0)
    assert len(resting(app)) == 4
    strat.quotes = {"BTC": Quote(99, None, 100, 10)}  # 片側だけ + 書かなかった銘柄
    await run(app, m, 1)
    assert set(resting(app)) == {("BTC", "buy")}
    strat.quotes = {}  # 全部取り消す
    await run(app, m, 2)
    assert resting(app) == {}
    await run(app, m, 3, 50.0)
    assert not await db.query("SELECT * FROM fills")

    # 気配を返さなかった回 (None / 目標比率) も残さない
    for other in (None, 0.0):
        strat.quotes = {"BTC": Q, "ETH": Q}
        await run(app, m, 4, 100.0)
        assert len(resting(app)) == 4
        strat.quotes = other
        await run(app, m, 5)
        assert resting(app) == {}
    assert not await errors(db)


async def test_buy_and_sell_can_fill_in_the_same_round():
    app, db, m, _, strat = quote_app({"BTC": Q, "ETH": Q}, coins=("BTC", "ETH"))
    await run(app, m, 0)
    await run(app, m, 1, BTC=98.0, ETH=102.0)
    fills = await db.query("SELECT * FROM fills ORDER BY id")
    assert [(f["instrument"], f["side"], f["price"]) for f in fills] == [("BTC", "buy", 99), ("ETH", "sell", 101)]
    assert [(f.instrument, f.side) for f in strat.fills[1]] == [("BTC", "buy"), ("ETH", "sell")]
    pos = (await state(db, "fast"))["portfolio"]["positions"]
    assert pos["BTC"][0] == pytest.approx(100 / 99) and pos["ETH"][0] == pytest.approx(-100 / 101)
    # 約定しなかった側 (BTC の売り・ETH の買い) は置いたまま
    assert set(resting(app)) == {("BTC", "sell"), ("ETH", "buy")}


async def test_resting_quotes_are_cancelled_when_the_bot_is_not_running():
    # 止まっているのを見た回に消える (DB の status だけが変わった場合)
    app, db, m, _, _ = quote_app()
    await run(app, m, 0)
    await app.store.set_status("fast", "halted", "x")
    await run(app, m, 1, 90.0)
    assert resting(app) == {} and not await db.query("SELECT * FROM fills")

    # 手動の停止・再開は、その場で消す (回と回の間に停止 → 再開されても残らない)
    for action in ("halt", "resume"):
        app, db, m, _, _ = quote_app()
        await run(app, m, 0)
        assert (await app.handle("POST", f"https://w/api/bots/fast/{action}", {}, now=NOW + 1000)).status == 200
        assert resting(app) == {}
    await app.handle("POST", "https://w/api/bots/fast/resume", {}, now=NOW + 2000)
    await run(app, m, 1, 90.0)  # 再開後: 置き直しは post-only で拒否されるので約定しない
    assert not await db.query("SELECT * FROM fills")


async def test_resting_quotes_are_cancelled_on_risk_halt():
    big = Quote(99, 101, 5000, 0)
    app, db, m, _, _ = quote_app({"BTC": big}, risk=Risk(max_drawdown=0.03))
    await run(app, m, 0)
    await run(app, m, 1, 98.9)  # 買い 5000 USD が約定
    assert ("BTC", "sell") in resting(app)
    await run(app, m, 2, 98.0)  # 含み損で停止 → 手仕舞い
    s = await state(db, "fast")
    assert s["status"] == "halted" and not s["portfolio"]["positions"]
    assert resting(app) == {}
    assert [f["reason"] for f in await db.query("SELECT * FROM fills ORDER BY id")] == ["quote", "halt"]


async def test_resting_quotes_are_cancelled_on_liquidation():
    big = Quote(99, 101, 20_000, 0)  # 資金 1000 に対して 20 倍
    app, db, m, http, _ = quote_app({"BTC": big}, risk=Risk(max_drawdown=None))
    await run(app, m, 0)
    await run(app, m, 1, 98.9)
    assert ("BTC", "sell") in resting(app)
    await run(app, m, 2, 90.0)
    assert any("liquidated" in p for p in http.posts)
    assert resting(app) == {} and not (await state(db, "fast"))["portfolio"]["positions"]


async def test_resting_quotes_are_cancelled_when_the_price_is_missing():
    app, db, m, _, _ = quote_app()
    await run(app, m, 0)
    m.no_price = True
    await run(app, m, 1)
    assert resting(app) == {} and "no price" in (await errors(db))[0]
    m.no_price = False
    await run(app, m, 2, 90.0)  # 値段が見えなかった間に突き抜けていても、約定にしない
    assert not await db.query("SELECT * FROM fills")


async def test_resting_quotes_are_cancelled_when_the_strategy_cannot_be_called():
    app, db, m, _, strat = quote_app()
    await run(app, m, 0)
    app.fast_cache["fast"].bars = {}  # 足が足りない状態
    await run(app, m, 1, 90.0)
    assert resting(app) == {} and len(strat.fills) == 1
    assert not await db.query("SELECT * FROM fills")


async def test_resting_quotes_survive_a_failed_candle_refresh():
    """足の取り直しに失敗しても戦略は古い足で呼ばれる (気配を返した回なので、置いた指値も約定も続く)"""
    app, db, m, _, strat = quote_app()
    await run(app, m, 0)
    m.fail_recent = True
    await app.fast_scheduled(NOW + HOUR, app.fast_bots)
    assert "古い足のまま" in (await errors(db))[0] and len(resting(app)) == 2
    m.price = 98.0
    await app.fast_scheduled(NOW + HOUR + 5000, app.fast_bots)
    assert len(await db.query("SELECT * FROM fills")) == 1


async def test_resting_quotes_are_cancelled_on_reload():
    app, _, m, _, _ = quote_app()
    await run(app, m, 0)
    assert resting(app)
    app.replace_bots(app.bots, "def456")
    assert app.fast_cache == {}


async def test_strategy_error_drops_the_fills_of_that_round_and_the_resting_quotes():
    """約定を口座に反映したあと戦略が落ちたら、その回の約定は無かったことにし、置いてある指値も消す"""
    app, db, m, _, strat = quote_app()
    await run(app, m, 0)
    v = (await state(db, "fast"))["account_version"]
    strat.boom = True
    await run(app, m, 1, 98.0)
    assert len(strat.fills[1]) == 1  # 戦略には渡ったが
    s = await state(db, "fast")
    assert not await db.query("SELECT * FROM fills") and not s["portfolio"]["positions"]  # 記録も口座も変わらない
    assert s["account_version"] == v and resting(app) == {}
    assert "boom" in (await errors(db))[0]

    strat.boom = False
    await run(app, m, 2)  # 次の回: 指値は無いので約定しない。置き直しも post-only で拒否 (値段 98 <= 買い 99)
    assert not await db.query("SELECT * FROM fills") and strat.fills[2] == []
    assert set(resting(app)) == {("BTC", "sell")}


async def test_quotes_on_live_are_an_error():
    app, db, m, _, _ = quote_app(mode="live", deploy=["live"])
    await run(app, m, 0)
    errs = await errors(db)
    assert len(errs) == 1 and "気配" in errs[0] and "本番発注は未実装" in errs[0]
    assert resting(app) == {} and not await db.query("SELECT * FROM fills")


async def test_invalid_quotes_are_an_error_and_nothing_rests():
    """normalize_quotes の制約はそのまま (逆転した気配など)"""
    app, db, m, _, strat = quote_app()
    await run(app, m, 0)
    strat.quotes = {"BTC": Quote(101, 99, 100)}
    await run(app, m, 1)
    assert "逆転" in (await errors(db))[0] and resting(app) == {}


async def test_risk_breach_halts_and_flattens():
    db, http, m = make_db(), FakeHttp(), FakeMarket()
    app = make_app([fast_bot(lambda ctx: 1)], db, m, http)
    await app.fast_scheduled(NOW, app.fast_bots)
    m.price = 50.0
    await app.fast_scheduled(NOW + 5000, app.fast_bots)
    s = await state(db, "fast")
    assert s["status"] == "halted" and "drawdown" in s["halt_reason"] and not s["portfolio"]["positions"]
    n = len(await db.query("SELECT * FROM fills"))
    await app.fast_scheduled(NOW + 10_000, app.fast_bots)  # 止まったあとは戦略を呼ばない
    assert len(await db.query("SELECT * FROM fills")) == n


async def test_funding_is_settled_once_per_candle():
    db, m = make_db(), FakeMarket(3000, rate=0.0001)
    bot = fast_bot(lambda ctx: -1 if ctx.position.qty == 0 else None, instruments={"main": perp("ETH")}, symbol=None, leverage=3)
    app = make_app([bot], db, m)
    await app.fast_scheduled(NOW, app.fast_bots)
    s = await state(db, "fast")
    qty = -s["portfolio"]["positions"]["main"][0]
    assert qty > 0
    for t in (NOW + 3 * HOUR, NOW + 3 * HOUR + 5000):  # 3 時間後: 3 回分を 1 度だけ受け取る
        await app.fast_scheduled(t, app.fast_bots)
    s2 = await state(db, "fast")
    gained = s2["portfolio"]["cash"]["hyperliquid"] - s["portfolio"]["cash"]["hyperliquid"]
    assert gained == pytest.approx(qty * 3000 * 0.0001 * 3, rel=1e-6)
    assert m.funding_calls == 2


async def test_same_error_is_reported_once_a_minute():
    def boom(ctx):
        raise RuntimeError("boom")

    db, http = make_db(), FakeHttp()
    app = make_app([fast_bot(boom)], db, http=http)
    for i in range(12):  # 5 秒おきに 55 秒ぶん
        await app.fast_scheduled(NOW + i * 5000, app.fast_bots)
    assert len(await errors(db)) == 1 and len([p for p in http.posts if "boom" in p]) == 1
    await app.fast_scheduled(NOW + ERROR_NOTIFY_MS, app.fast_bots)
    assert len(await errors(db)) == 2 and len([p for p in http.posts if "boom" in p]) == 2


async def test_failed_refresh_keeps_old_candles_and_backs_off():
    """足が取れなくても判断は止めない (古い足で続ける)。取得元は叩き続けない"""
    calls = []
    db, m = make_db(), FakeMarket()
    app = make_app([fast_bot(lambda ctx: calls.append(ctx.candles[-1].time))], db, m)
    await app.fast_scheduled(NOW, app.fast_bots)
    m.fail_recent = True
    t = NOW + HOUR
    await app.fast_scheduled(t, app.fast_bots)
    await app.fast_scheduled(t + 5000, app.fast_bots)  # まだ取り直さない
    assert m.recent_calls == 2 and calls == [CANDLE] * 3
    assert len(await errors(db)) == 1 and "古い足のまま" in (await errors(db))[0]
    assert (await state(db, "fast"))["last_candle"] == CANDLE

    m.fail_recent = False
    await app.fast_scheduled(t + REFRESH_RETRY_MS, app.fast_bots)
    assert m.recent_calls == 3 and calls[-1] == CANDLE + HOUR
    assert (await state(db, "fast"))["last_candle"] == CANDLE + HOUR


async def test_no_candles_yet_means_no_strategy_call():
    calls = []
    db, m = make_db(), FakeMarket()
    m.fail_recent = True
    app = make_app([fast_bot(lambda ctx: calls.append(1))], db, m)
    await app.fast_scheduled(NOW, app.fast_bots)
    assert not calls and "戦略は呼んでいません" in (await errors(db))[0]


async def test_live_order_failure_halts_instead_of_retrying_every_few_seconds():
    """発注が通ったか分からないまま、数秒後に別の発注 ID で出し直さない (二重発注の防止)"""
    db, http = make_db(), FakeHttp()
    app = make_app([fast_bot(lambda ctx: 1, deploy=["live"])], db, http=http, mode="live")  # 鍵が無いので発注は失敗する
    await app.fast_scheduled(NOW, app.fast_bots)
    s = await state(db, "fast")
    assert s["status"] == "halted" and "order failed" in s["halt_reason"]
    assert not await db.query("SELECT * FROM fills")
    assert any("halted" in p for p in http.posts)


async def test_one_failing_bot_does_not_stop_the_others():
    def boom(ctx):
        raise RuntimeError("boom")

    db = make_db()
    app = make_app([fast_bot(boom, id="bad"), fast_bot(lambda ctx: 1, id="good")], db)
    await app.fast_scheduled(NOW, app.fast_bots)
    assert len(await db.query("SELECT * FROM fills WHERE bot_id='good'")) == 1


# ---- 毎分 tick と分ける ----


async def test_minute_tick_does_not_run_fast_bots():
    calls = []
    db = make_db()
    slow = Bot(id="slow", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, strategy=lambda ctx: calls.append("slow"))
    app = make_app([fast_bot(lambda ctx: calls.append("fast")), slow], db)
    await app.scheduled("* * * * *", NOW)
    assert (await app.handle("POST", "https://w/api/tick", {}, now=NOW + HOUR)).status == 200
    assert calls == ["slow", "slow"]
    assert not await db.query("SELECT * FROM bot_state WHERE bot_id='fast'")
    # 数は今まで通り全 bot (/healthz・ダッシュボード・API は高頻度 bot も対象)
    assert (await db.query("SELECT bots FROM heartbeat"))[0]["bots"] == 2
    health = json.loads((await app.handle("GET", "https://w/healthz", {}, now=NOW)).body)
    assert health["ok"] and health["bots"] == 2
    assert [b["id"] for b in json.loads((await app.handle("GET", "https://w/api/bots", {}, now=NOW)).body)] == ["fast", "slow"]


# ---- サーバーのループ ----


def test_slots_are_aligned_to_the_interval():
    assert next_slot(12_300, 5000) == 15_000
    assert next_slot(15_000, 5000) == 20_000  # ちょうどの時刻は「次」
    a, b = fast_bot(id="a", interval=5), fast_bot(id="b", interval=2)
    slots = sync_slots({}, [a, b], 12_300)
    assert slots == {"a": 15_000, "b": 14_000}
    # 前からいる bot はそのまま、消えた bot は外れ、増えた bot は次の刻みから
    c = fast_bot(id="c", interval=1.5)
    assert sync_slots(slots, [a, c], 14_100) == {"a": 15_000, "c": 15_000}


def test_only_due_bots_are_taken_and_missed_slots_are_skipped():
    a, b = fast_bot(id="a", interval=5), fast_bot(id="b", interval=2)
    slots = {"a": 15_000, "b": 14_000}
    assert take_due(slots, [a, b], 13_999) == []
    assert [(t, [x.id for x in due]) for t, due in take_due(slots, [a, b], 14_050)] == [(14_000, ["b"])]
    assert [(t, [x.id for x in due]) for t, due in take_due(slots, [a, b], 15_010)] == [(14_000, ["b"]), (15_000, ["a"])]
    # 同じ時刻に期限が来た bot はまとめて 1 回
    assert [(t, [x.id for x in due]) for t, due in take_due({"a": 20_000, "b": 20_000}, [a, b], 20_001)] == [(20_000, ["a", "b"])]
    # 長引いて何回か過ぎた: 過ぎた回は飛ばし、いちばん最近の予定時刻で 1 回だけ
    assert [(t, [x.id for x in due]) for t, due in take_due(slots, [b], 21_500)] == [(20_000, ["b"])]
    assert next_slot(21_900, 2000) == 22_000  # 終わったあとの時刻から次を決める


class LoopApp:
    def __init__(self, bots, stop, stop_after):
        self.fast_bots = list(bots)
        self.calls = []
        self.stop, self.stop_after = stop, stop_after
        self.running = False

    async def fast_scheduled(self, now, due):
        assert not self.running  # 回は重ならない
        self.running = True
        await asyncio.sleep(0)
        self.calls.append((now, [b.id for b in due]))
        self.running = False
        if len(self.calls) >= self.stop_after:
            self.stop.set()
        if len(self.calls) == 1:
            raise RuntimeError("x")  # 落ちてもループは止まらない


async def test_fast_loop_runs_due_bots_survives_errors_and_stops_between_rounds():
    stop = asyncio.Event()
    app = LoopApp([fast_bot(id="a", interval=1)], stop, 3)
    t = [1_800_000_000.0]

    def clock():  # 呼ぶたびに 3 秒進む時計 (常に期限が来ている = 待たない)
        t[0] += 3
        return t[0]

    await asyncio.wait_for(run_fast(app, stop, asyncio.Lock(), clock), timeout=5)
    times = [c[0] for c in app.calls]
    assert len(times) == 3 and all(c[1] == ["a"] for c in app.calls)
    assert times == sorted(set(times)) and all(x % 1000 == 0 for x in times)
    assert len({x // 1000 for x in times}) == 3  # 発注 ID (秒単位) が重ならない


async def test_fast_loop_waits_for_the_lock_and_does_not_run_after_stop():
    stop, lock = asyncio.Event(), asyncio.Lock()
    app = LoopApp([fast_bot(id="a", interval=1)], stop, 1)
    t = [1_800_000_000.0]

    def clock():
        t[0] += 3
        return t[0]

    await lock.acquire()  # 毎分 tick が動いている間
    task = asyncio.ensure_future(run_fast(app, stop, lock, clock))
    await asyncio.sleep(0.05)
    assert app.calls == []
    stop.set()
    lock.release()
    await asyncio.wait_for(task, timeout=5)
    assert app.calls == []  # 待っている間に停止の合図が来たら、もう動かさない


async def test_fast_loop_idles_without_fast_bots():
    stop = asyncio.Event()
    app = LoopApp([], stop, 1)
    task = asyncio.ensure_future(run_fast(app, stop))
    await asyncio.sleep(0.05)
    assert not task.done()  # 0 個でも止まらない (リロードで増えるかもしれない)
    stop.set()
    await asyncio.wait_for(task, timeout=5)


async def test_minute_loop_takes_the_same_lock():
    """run_schedule は lock を渡しても今まで通り止まる (合図は tick の合間に見る)"""
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(run_schedule(make_app([]), stop, asyncio.Lock()), timeout=5)


# ---- 読み直し ----

BOT_SRC = """from tbf import Bot
bot = Bot(id="{id}", symbol="BTCUSDT", timeframe="1h", lookback={lookback}, capital=1000, strategy=lambda ctx: None)
"""


@pytest.fixture
def tmp_bots(tmp_path, monkeypatch):
    """tmp の bots/ を import できるようにし、終わったら本物の bots を sys.modules に戻す"""
    is_bots = lambda n: n == "bots" or n.startswith("bots.")  # noqa: E731
    saved = {n: m for n, m in sys.modules.items() if is_bots(n)}
    d = tmp_path / "bots"
    d.mkdir()
    (d / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    # 同じ秒・同じ長さの書き換えだと古い .pyc が使われるので、テストでは .pyc を作らない
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    yield d
    for n in [n for n in sys.modules if is_bots(n)]:
        del sys.modules[n]
    sys.modules.update(saved)
    importlib.invalidate_caches()


def write_bot(d, id, lookback=10, src=BOT_SRC):
    (d / id).mkdir(exist_ok=True)
    (d / id / "bot.py").write_text(src.format(id=id, lookback=lookback))


def test_reload_picks_up_changed_added_and_removed_bots(tmp_bots):
    write_bot(tmp_bots, "aaa", 10)
    write_bot(tmp_bots, "bbb", 10)
    assert [(b.id, b.lookback) for b in reload_all(tmp_bots)] == [("aaa", 10), ("bbb", 10)]
    write_bot(tmp_bots, "aaa", 20)
    (tmp_bots / "bbb" / "bot.py").unlink()
    write_bot(tmp_bots, "ccc", 30)
    assert [(b.id, b.lookback) for b in reload_all(tmp_bots)] == [("aaa", 20), ("ccc", 30)]
    assert "bots.bbb.bot" not in sys.modules


def test_reload_is_all_or_nothing(tmp_bots):
    write_bot(tmp_bots, "aaa", 10)
    reload_all(tmp_bots)
    before = {n: m for n, m in sys.modules.items() if n == "bots" or n.startswith("bots.")}
    write_bot(tmp_bots, "aaa", 20)  # 先に読まれる側は通る
    write_bot(tmp_bots, "zzz", src="this is not python {id} {lookback}\n")
    with pytest.raises(SyntaxError):
        reload_all(tmp_bots)
    after = {n: m for n, m in sys.modules.items() if n == "bots" or n.startswith("bots.")}
    assert after.keys() == before.keys() and all(after[n] is before[n] for n in before)
    assert sys.modules["bots.aaa.bot"].bot.lookback == 10


def test_templates_are_not_loaded_and_fast_template_is_a_valid_fast_bot(tmp_bots):
    assert not [i for i in bot_ids() if i.startswith("_")]
    assert (ROOT / "bots" / "_template_fast" / "bot.py").exists()
    (tmp_bots / "from_template").mkdir()
    src = (ROOT / "bots" / "_template_fast" / "bot.py").read_text().replace("__BOT_ID__", "from_template")
    (tmp_bots / "from_template" / "bot.py").write_text(src)
    (bot,) = reload_all(tmp_bots)
    assert bot.interval == 5 and bot.timeframe == "1m" and bot.deploy == ("paper",)
    from scripts import check_bots

    assert not check_bots.price_errors(bot) and not check_bots.live_errors(bot)


async def test_reload_replaces_bots_and_build():
    db = make_db()
    app = make_app([fast_bot(id="old")], db)
    app.fast_cache["old"] = object()
    new = [fast_bot(id="new_fast"), Bot(id="new_slow", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, strategy=lambda ctx: None),
           Bot(id="live_only", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, deploy=["live"], strategy=lambda ctx: None)]
    assert await reload_bots(app, load=lambda: new, head=lambda: "def456")
    assert [b.id for b in app.bots] == ["new_fast", "new_slow"] and app.build == "def456"
    assert [b.id for b in app.fast_bots] == ["new_fast"] and [b.id for b in app.tick_bots] == ["new_slow"]
    assert app.fast_cache == {}
    ev = await db.query("SELECT * FROM events")
    assert len(ev) == 1 and ev[0]["level"] == "info" and ev[0]["message"] == "reloaded: build def456 / 2 bot(s)"
    # 次の毎分 tick は新しい版として記録される (deploy_guard.py verify が見るもの)
    await app.scheduled("* * * * *", NOW)
    h = json.loads((await app.handle("GET", "https://w/healthz", {}, now=NOW)).body)
    assert h["build"] == "def456" and h["last_tick_build"] == "def456"


async def test_failed_reload_keeps_old_bots():
    def broken():
        raise SyntaxError("bad bot")

    db, http = make_db(), FakeHttp()
    app = make_app([fast_bot(id="old")], db, http=http)
    assert not await reload_bots(app, load=broken, head=lambda: "def456")
    assert [b.id for b in app.bots] == ["old"] and app.build == "abc"
    ev = await db.query("SELECT * FROM events")
    assert len(ev) == 1 and ev[0]["level"] == "error" and "reload failed" in ev[0]["message"] and ev[0]["bot_id"] is None
    assert any("reload failed" in p for p in http.posts)


async def test_reload_refuses_a_live_bot_on_an_unsupported_venue():
    db = make_db()
    ok = Bot(id="ok", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, deploy=["live"], strategy=lambda ctx: None)
    app = make_app([ok], db, mode="live")
    bad = Bot(id="bad", instruments={"main": perp("BTC")}, timeframe="1h", lookback=10, capital=1000, deploy=["live"], strategy=lambda ctx: None)
    assert not await reload_bots(app, load=lambda: [ok, bad], head=lambda: "def456")
    assert [b.id for b in app.bots] == ["ok"] and app.build == "abc"


async def test_sighup_reloads_between_ticks():
    stop, hup, lock = asyncio.Event(), asyncio.Event(), asyncio.Lock()
    done = []

    async def reload(app):
        assert lock.locked()
        done.append(1)
        if len(done) == 1:
            raise RuntimeError("x")  # 落ちても次の合図を受ける
        return True

    task = asyncio.ensure_future(run_reload(None, stop, hup, lock, reload))
    await lock.acquire()  # tick の途中
    hup.set()
    await asyncio.sleep(0.02)
    assert done == []  # 終わるまで待つ
    lock.release()
    await asyncio.sleep(0.02)
    assert done == [1] and not hup.is_set()
    hup.set()
    await asyncio.sleep(0.02)
    assert done == [1, 1]
    stop.set()
    await asyncio.wait_for(task, timeout=5)


# ---- 確定足がまだ届いていないとき ----


async def test_candles_are_topped_up_when_the_latest_closed_candle_is_not_there_yet():
    """足の境目の直後は、取得元が確定足をまだ返さないことがある。取り直さないと、鮮度を見る戦略は次の足まで黙る"""
    from tbf.worker.fast import TOPUP_GRACE_MS, TOPUP_RETRY_MS

    class LateMarket(FakeMarket):
        late = True

        async def recent(self, symbol, timeframe, count, now):
            cs = await super().recent(symbol, timeframe, count + 1, now)
            return cs[:-1] if self.late else cs[1:]  # 遅れているときは、直近の確定足が欠けている

    seen = []
    m = LateMarket()
    bot = fast_bot(lambda ctx: seen.append(ctx.candles[-1].time), lookback=5)
    db = make_db()
    app = make_app([bot], db, m)
    t = NOW // HOUR * HOUR + 5_000  # 足が確定した 5 秒後
    closed = t // HOUR * HOUR - HOUR

    await app.fast_scheduled(t, app.fast_bots)
    assert m.recent_calls == 1 and seen[-1] == closed - HOUR  # 古い足のまま戦略は呼ばれる (どうするかは戦略が決める)
    version = (await state(db, "fast"))["account_version"]

    await app.fast_scheduled(t + TOPUP_RETRY_MS - 1000, app.fast_bots)
    assert m.recent_calls == 1  # 間隔が来るまでは取り直さない
    m.late = False
    await app.fast_scheduled(t + TOPUP_RETRY_MS, app.fast_bots)
    assert m.recent_calls == 2 and seen[-1] == closed  # 足だけ取り直して、そろった
    assert (await state(db, "fast"))["account_version"] == version  # equity 点・受け払いはやり直さない
    await app.fast_scheduled(t + 2 * TOPUP_RETRY_MS, app.fast_bots)
    assert m.recent_calls == 2  # そろったら、次の足まで取り直さない

    # 足そのものが無い銘柄 (約定が無かった足) では、いつまでも取り直さない
    m2 = LateMarket()
    app2 = make_app([fast_bot(lookback=5)], market=m2)
    for dt in range(5_000, TOPUP_GRACE_MS + 60_000, 5_000):
        await app2.fast_scheduled(NOW // HOUR * HOUR + dt, app2.fast_bots)
    assert 2 <= m2.recent_calls <= TOPUP_GRACE_MS // TOPUP_RETRY_MS + 1


# ---- 手動の停止が回の途中に入ったとき ----


async def test_manual_halt_during_the_candle_fetch_stops_that_round():
    """HTTP の停止は回の順番待ちの外で動く。足の取得 (通信) を待つ間に入ったら、その回は約定も発注もしない。
    見ないと「止めたのに、この回の約定で持ち高が残る」が起きる"""
    app, db, m, http, strat = quote_app()
    await run(app, m, 0)
    assert len(resting(app)) == 2

    real_recent = m.recent

    async def recent_with_halt(symbol, timeframe, count, now):
        await app.handle("POST", "https://w/api/bots/fast/halt?flatten=true", {}, now=now)
        return await real_recent(symbol, timeframe, count, now)

    m.recent = recent_with_halt
    m.price = 98.0  # 買い指値 (99) を突き抜けている
    await app.fast_scheduled(NOW + HOUR, app.fast_bots)  # 確定足が変わる回 = 足を取りに行く回
    s = await state(db, "fast")
    assert s["status"] == "halted" and not s["portfolio"]["positions"]
    assert not await db.query("SELECT * FROM fills")
    assert resting(app) == {}
    assert len(strat.fills) == 1  # 戦略も呼ばれていない


async def test_quote_fill_is_not_recorded_when_the_account_cannot_be_saved():
    """口座の保存が通ってから約定を記録する (口座に無い約定を fills に残さない)"""
    app, db, m, http, strat = quote_app()
    await run(app, m, 0)

    real = app.store.save_account

    async def refuse(row):
        return False

    app.store.save_account = refuse
    await run(app, m, 1, 98.8)
    assert not await db.query("SELECT * FROM fills")
    assert resting(app) == {}  # 指値も戻さない (次の回に同じ約定を数え直さない)
    assert any("保存できませんでした" in e["message"] for e in await db.query("SELECT message FROM events"))

    app.store.save_account = real
    await run(app, m, 2)
    assert not await db.query("SELECT * FROM fills") and not (await state(db, "fast"))["portfolio"]["positions"]
