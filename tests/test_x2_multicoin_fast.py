"""
x2_multicoin_fast: x2_multicoin (Hyperliquid 先物 4 銘柄のマーケットメイク) の高頻度版。通信なし。

見張るのは次の 5 つ。
  1. 移植の正しさ: バックテストの呼ばれ方 (足の確定時に 1 回、いまの値段 = 終値) では元の x2_multicoin と同じ気配・同じ約定
  2. 秒単位で変えた所: BTC の合図 (片側の見送り / 中心のずらしの刻み)、約定直後の在庫、同じ側は 1 足に 1 回、鮮度
  3. 何も起きない回に state を書き換えないこと、同じ気配を返し続けること (置き直さない)
  4. 大きさと歯止めが元と同じであること
  5. 高頻度の経路 (tbf.worker.fast) を通したときの動き
"""

import importlib
import json
import math
import random
from pathlib import Path

import pytest

from scripts import check_bots as build
from tbf import Context, Quote
from tbf.backtest.engine import backtest
from tbf.core.types import Candle, Fill, Position
from tbf.registry import load_bot
from tbf.worker.app import App, Settings
from tbf.worker.db import SqliteDB
from tbf.worker.fast import Resting

ROOT = Path(__file__).resolve().parent.parent
BOT_ID = "x2_multicoin_fast"
ORIG_ID = "x2_multicoin"
mod = importlib.import_module(f"bots.{BOT_ID}.bot")
orig = importlib.import_module(f"bots.{ORIG_ID}.bot")
BOT = load_bot(BOT_ID)
ORIG = load_bot(ORIG_ID)
P = BOT.params
M5 = 300_000
T0 = 1_767_225_600_000  # 2026-01-01 (5 分足の境目)
COINS = ("ETH", "LINK", "AVAX", "SOL")
N = BOT.lookback
STEP = P["shift_step_bps"]


def wiggle(n=N, base=100.0, amp=0.001):
    """終値が base の上下に amp ずつ振れる足 (σ が 0 にならないように)"""
    closes = [base * math.exp(amp * (i % 2)) for i in range(n)]
    return [Candle(T0 + i * M5, closes[i - 1] if i else c, max(c, closes[i - 1] if i else c), min(c, closes[i - 1] if i else c), c) for i, c in enumerate(closes)]


def flat(n=N, price=50_000.0):
    return [Candle(T0 + i * M5, price, price, price, price) for i in range(n)]


def market(btc=None):
    return {**{c: wiggle() for c in COINS}, "BTC": btc or flat()}


def btc_ending(*closes):
    """最後の何本かの終値だけ変えた BTC の足"""
    b = flat()
    k = len(closes)
    return b[:-k] + [Candle(c.time, c.open, c.high, c.low, px) for c, px in zip(b[-k:], closes)]


BARS = market()
CLOSE = T0 + N * M5  # 最後の足が確定した時刻 (= いま気配を置いている足の開始時刻)
BASE = BARS["ETH"][-1].close
SIGMA = mod.sigma_of([c.close for c in BARS["ETH"]], P["sigma_bars"])
BID, ASK = mod.quote_prices(BASE, SIGMA, 0.0, P)


def ctx_for(bars=BARS, now=CLOSE, state=None, holdings=None, fills=(), mode="paper", bot=BOT, **prices):
    """戦略に渡す Context。値段を指定しない銘柄は、最後の確定足の終値 (バックテストと同じ)"""
    px = {a: cs[-1].close for a, cs in bars.items() if cs}
    px.update(prices)
    return Context(
        time=now, bars=bars, funding_history={}, holdings=holdings or {}, weights={}, cash=bot.capital, equity=bot.capital,
        params=bot.params, state=state if state is not None else {}, mode=mode, instruments=dict(bot.instruments),
        primary=bot.primary, leverage=bot.leverage, fills=list(fills), prices=px,
    )


def quotes(**kw):
    return mod.strategy(ctx_for(**kw)).quotes


def fill(side, coin="ETH", time=CLOSE + 60_000):
    return Fill(time, side, 0.4, 100.0, 0.0, instrument=coin)


# ---- 1. 移植の正しさ (バックテストの呼ばれ方では元と同じ) ----


@pytest.mark.parametrize("move_bps", [0, 4, 10, 14.9, 15.1, 20, 200, -4, -14.9, -15.1, -20, -200])
def test_quotes_at_a_bar_close_equal_the_original(move_bps):
    bars = market(btc_ending(50_000.0, 50_010.0, 50_020.0, 50_020.0 * math.exp(move_bps / 10_000)))
    state = {"inv": {"ETH": 4, "SOL": -5, "LINK": 1}}
    held = {"ETH": Position(1.6, 100.0), "SOL": Position(-2.0, 100.0), "LINK": Position(2.6, 100.0)}
    fills = [Fill(CLOSE - M5, "buy", 0.4, 100.0, 0.0, instrument="ETH")]  # バックテストの約定時刻は足の開始時刻
    s1, s2 = json.loads(json.dumps(state)), json.loads(json.dumps(state))
    want = orig.strategy(ctx_for(bars, state=s1, holdings=held, fills=fills, mode="backtest", bot=ORIG))
    got = mod.strategy(ctx_for(bars, state=s2, holdings=held, fills=fills, mode="backtest"))
    assert got.quotes == want.quotes and got.quotes  # 値段は丸めずに一致 (同じ式・同じ入力)
    assert s2["inv"] == {k: v for k, v in s1["inv"].items() if k in s2["inv"]} and s2["inv"]["ETH"] == 5


def random_walk(seed, n, price, vol):
    rnd = random.Random(seed)
    out, last = [], price
    for i in range(n):
        o = last * math.exp(rnd.gauss(0, vol / 4))  # 始値が前の終値からずれる足 (post-only の拒否) も混ぜる
        c = o * math.exp(rnd.gauss(0, vol))
        h = max(o, c) * math.exp(abs(rnd.gauss(0, vol)))
        lo = min(o, c) * math.exp(-abs(rnd.gauss(0, vol)))
        out.append(Candle(T0 + i * M5, o, h, lo, c))
        last = c
    return out


def test_backtest_gives_the_same_fills_as_the_original():
    bars = {c: random_walk(i, 1500, 100.0, 0.002) for i, c in enumerate(COINS)}
    bars["BTC"] = random_walk(99, 1500, 50_000.0, 0.0012)  # 15 分で ±15bps を超える足が混ざる大きさ
    a, b = backtest(ORIG, bars), backtest(BOT, bars)
    key = lambda r: [(f.time, f.instrument, f.side, f.price, f.qty) for f in r.fills]  # noqa: E731
    assert len(a.fills) > 50 and key(a) == key(b)
    assert b.metrics.end_equity == a.metrics.end_equity and b.fees == a.fees
    assert (b.limit_orders, b.limit_maker_fills) == (a.limit_orders, a.limit_maker_fills)
    # 片側の見送りと在庫の上限が、この系列で実際に効いている (効いていない系列で一致しても確認にならない)
    assert a.limit_orders < 2 * len(COINS) * (1500 - N)


# ---- 2a. BTC の合図 (秒単位) ----


def test_lead_returns_use_the_price_now_against_the_close_15_minutes_before():
    btc = btc_ending(50_000.0, 50_100.0, 50_200.0, 50_300.0)
    lag = 3 * M5
    # 足の確定時: 元の「最後の終値 ÷ 3 本前の終値」と同じ値で、確定後のぶんは 0
    want = orig.lead_return(btc, lag)
    assert mod.lead_returns(btc, 50_300.0, CLOSE, lag, M5) == (want, 0.0)
    assert want == pytest.approx(math.log(50_300 / 50_000))
    # 足の途中: 分母は同じ足 (15 分前までに確定した最後の終値)、分子はいまの値段
    at_close, since = mod.lead_returns(btc, 50_400.0, CLOSE + 120_000, lag, M5)
    assert at_close == want and since == pytest.approx(math.log(50_400 / 50_300))
    # 途中の足が欠けていたら、それより前で最後に確定していた足を使う
    assert mod.lead_returns(btc[:-4] + btc[-3:], 50_300.0, CLOSE, lag, M5)[0] == pytest.approx(math.log(50_300 / 50_000))
    assert mod.lead_returns(btc[-2:], 50_300.0, CLOSE, lag, M5) == (0.0, 0.0)
    assert mod.lead_returns([], 50_300.0, CLOSE, lag, M5) == (0.0, 0.0)
    assert mod.lead_returns(btc, 0.0, CLOSE, lag, M5) == (0.0, 0.0)


@pytest.mark.parametrize("move,dropped,kept", [(+0.002, "ask", "bid"), (-0.002, "bid", "ask")])
def test_the_side_against_btc_is_pulled_on_the_tick_btc_moves(move, dropped, kept):
    now = CLOSE + 65_000  # 足の途中。確定足は変わっていない
    assert all(q.bid and q.ask for q in quotes(now=now).values())
    moved = quotes(now=now, BTC=50_000.0 * math.exp(move))
    assert set(moved) == set(COINS)
    for q in moved.values():
        assert getattr(q, dropped) is None and getattr(q, kept) is not None
    # 15bps を超えるまでは両側。BTC が戻れば次の回でまた両側
    assert all(q.bid and q.ask for q in quotes(now=now, BTC=50_000.0 * math.exp(math.copysign(0.00149, move))).values())
    assert all(q.bid and q.ask for q in quotes(now=now + 5_000).values())


def btc_at(bps):
    return 50_000.0 * math.exp(bps / 10_000)


def test_centre_shift_is_updated_only_after_btc_moves_a_full_step():
    """中心のずらしは、反映済みの値から shift_step_bps (15bps) 動いたときだけ更新する。それまで指値は 1 ビットも変わらない"""
    assert STEP == 15.0
    now, state = CLOSE + 65_000, {}
    # 見送り (片側が消える) と分けて見るため、買いだけを追う。BTC が上がる向きでは買いは消えない
    still = quotes(now=now, state=state)["ETH"]
    assert still == Quote(BID, ASK, 40.0, P["through_bps"])
    for bps in (0.3, -0.3, 7.0, -7.0, 14.9, -14.9):
        q = quotes(now=now, state=state, BTC=btc_at(bps))["ETH"]
        assert q == still and state == {}  # 置いたまま。state も書かない

    # 15bps 動いた: いまの値 (16bps) まで中心をずらす = 指値を 16 × btc_beta = 8bps 上げる。state に 1 回書く
    up = quotes(now=now + 5_000, state=state, BTC=btc_at(16.0))["ETH"]
    assert up.ask is None  # +15bps を超えたので売りは見送り
    assert up.bid == pytest.approx(mod.quote_prices(BASE, SIGMA, 16e-4, P)[0], rel=1e-12)
    assert up.bid == pytest.approx(BID * (1 + 8e-4), rel=1e-9)
    assert state == {"shift": [CLOSE, pytest.approx(16e-4)]}
    # そこから 15bps 動くまでは、また置いたまま (BTC が 16bps の前後で振れても置き直さない)
    before = json.dumps(state)
    for i, bps in enumerate((17.0, 15.5, 30.0, 1.5, 16.0)):
        assert quotes(now=now + 10_000 + i * 5_000, state=state, BTC=btc_at(bps))["ETH"].bid == up.bid
    assert json.dumps(state) == before
    # 反映済みの 16bps から 15bps 戻った: 更新
    back = quotes(now=now + 60_000, state=state, BTC=btc_at(0.5))["ETH"]
    assert back.bid == pytest.approx(mod.quote_prices(BASE, SIGMA, 0.5e-4, P)[0], rel=1e-12) and back.ask is not None
    assert state["shift"] == [CLOSE, pytest.approx(0.5e-4)]


def test_centre_shift_starts_from_the_original_value_on_every_new_bar_without_a_write():
    btc = btc_ending(50_000.0, 50_000.0, 50_000.0, btc_at(7.0))  # 確定時に +7bps
    bars = market(btc)
    state = {"shift": [CLOSE - M5, 20e-4]}  # 前の足の記録が残っている
    before = json.dumps(state)
    at_close = quotes(bars=bars, state=state)["ETH"]
    assert (at_close.bid, at_close.ask) == mod.quote_prices(BASE, SIGMA, orig.lead_return(btc, 3 * M5), P)
    # 確定後に 4bps 動いても (合計 11bps)、確定時の値のまま
    assert quotes(bars=bars, state=state, now=CLOSE + 100_000, BTC=btc[-1].close * math.exp(4e-4))["ETH"] == at_close
    assert json.dumps(state) == before


def test_shift_step_zero_follows_btc_every_tick_and_never_writes_state():
    bot = BOT.with_params(shift_step_bps=0.0)
    state = {}
    q = mod.strategy(ctx_for(now=CLOSE + 65_000, state=state, bot=bot, BTC=btc_at(2.0))).quotes["ETH"]
    assert q.bid == pytest.approx(mod.quote_prices(BASE, SIGMA, 2e-4, P)[0], rel=1e-12) and state == {}


# ---- 2b. 在庫 (約定した回に数え直す) ----


def test_inventory_is_updated_on_the_tick_of_the_fill_and_capped_at_once():
    now = CLOSE + 65_000
    state = {"inv": {"ETH": 4, "SOL": -4}, "hit": {}}
    held = {"ETH": Position(2.0, 100.0), "SOL": Position(-2.0, 100.0)}
    q = quotes(now=now, state=state, holdings=held, fills=[fill("buy", "ETH", now), fill("sell", "SOL", now)])
    assert state["inv"] == {"ETH": 5, "SOL": -5}
    assert q["ETH"].bid is None and q["ETH"].ask is not None  # 買いの上限。その回から出さない
    assert q["SOL"].ask is None and q["SOL"].bid is not None
    assert q["LINK"].bid and q["LINK"].ask

    # 次の足: 上限のまま。反対側が約定して枠が空いたら、その回から出す (約定した側はその足は休み)
    nxt = {a: cs[1:] + [Candle(cs[-1].time + M5, cs[-1].close, cs[-1].close, cs[-1].close, cs[-2].close)] for a, cs in BARS.items()}
    t = CLOSE + M5 + 20_000
    assert quotes(bars=nxt, now=t, state=state, holdings=held)["ETH"].bid is None
    q = quotes(bars=nxt, now=t + 5_000, state=state, holdings=held, fills=[fill("sell", "ETH", t + 5_000)])
    assert state["inv"]["ETH"] == 4 and q["ETH"].bid is not None and q["ETH"].ask is None


def test_inventory_count_restarts_after_a_flatten_and_notional_guard_backs_it_up():
    state = {"inv": {"ETH": 5}, "hit": {}}
    q = quotes(now=CLOSE + 5_000, state=state)  # 停止の手仕舞いで持ち高が無い
    assert state["inv"]["ETH"] == 0 and q["ETH"].bid is not None
    # 数え方がずれても、持ち高の評価額 (いまの値段で) が上限の 1.25 倍 (250 USD) を超えた側は出さない
    q = quotes(state={"inv": {"ETH": 1}}, holdings={"ETH": Position(2.6, 100.0), "AVAX": Position(-2.6, 100.0)})
    assert q["ETH"].bid is None and q["AVAX"].ask is None
    q = quotes(state={"inv": {"ETH": 1}}, holdings={"ETH": Position(2.4, 100.0)}, ETH=105.0)  # 2.4 × 105 = 252
    assert q["ETH"].bid is None


# ---- 2c. 同じ側は 1 足に 1 回まで ----


def test_a_filled_side_sits_out_the_rest_of_its_bar_only():
    now = CLOSE + 65_000
    state = {}
    held = {"ETH": Position(0.4, 100.0)}
    q = quotes(now=now, state=state, holdings=held, fills=[fill("buy", "ETH", now)])
    assert state == {"inv": {"ETH": 1}, "hit": {"ETH:buy": CLOSE}}
    assert q["ETH"].bid is None and q["ETH"].ask == ASK and q["LINK"].bid == BID
    # 同じ足のあいだは、値段が戻っても買いを出さない (足の最後の回まで)
    for t in (now + 5_000, CLOSE + M5 - 5_000):
        assert quotes(now=t, state=state, holdings=held)["ETH"].bid is None
    # 売りが約定したら売りも休み。次の足になれば両方出す
    q = quotes(now=now + 10_000, state=state, holdings=held, fills=[fill("sell", "ETH", now + 10_000)])
    assert "ETH" not in q and state["hit"] == {"ETH:buy": CLOSE, "ETH:sell": CLOSE}
    nxt = {a: cs[1:] + [Candle(cs[-1].time + M5, cs[-1].close, cs[-1].close, cs[-1].close, cs[-2].close)] for a, cs in BARS.items()}
    q = quotes(bars=nxt, now=CLOSE + M5, state=state, holdings=held)
    assert q["ETH"].bid is not None and q["ETH"].ask is not None


def test_a_fill_seen_exactly_at_the_bar_boundary_belongs_to_the_bar_that_just_ended():
    """足の境目の回で見つかった約定は、前の足に置いてあった気配のもの。新しい足の気配は妨げない"""
    nxt = {a: cs[1:] + [Candle(cs[-1].time + M5, cs[-1].close, cs[-1].close, cs[-1].close, cs[-2].close)] for a, cs in BARS.items()}
    state = {}
    t = CLOSE + M5
    q = quotes(bars=nxt, now=t, state=state, holdings={"ETH": Position(0.4, 100.0)}, fills=[fill("buy", "ETH", t)])
    assert state["hit"] == {"ETH:buy": CLOSE} and q["ETH"].bid is not None


# ---- 2d. 鮮度 ----


def test_no_quotes_on_stale_candles():
    now = CLOSE + 65_000
    assert set(quotes(now=now)) == set(COINS)  # 足の途中でも、直近の確定足が届いていれば出す
    assert set(quotes(now=CLOSE + M5 - 1)) == set(COINS)
    # 足が変わったのに新しい確定足が届いていない (取り直しの失敗): 全部引っ込める
    assert quotes(now=CLOSE + M5) == {} and quotes(now=CLOSE + M5 + 5_000) == {}
    # 1 銘柄だけ古い: その銘柄だけ出さない。BTC が古い: 合図が古いので全部出さない
    m = {**BARS, "LINK": BARS["LINK"][:-1]}
    assert set(quotes(bars=m, now=now)) == {"ETH", "AVAX", "SOL"}
    assert quotes(bars={**BARS, "BTC": BARS["BTC"][:-1]}, now=now) == {}
    assert quotes(bars={**BARS, "BTC": []}, now=now) == {}
    assert quotes(now=now, BTC=0.0) == {}


def test_fills_are_counted_even_when_the_candles_are_stale():
    state = {}
    t = CLOSE + M5 + 5_000
    assert quotes(now=t, state=state, holdings={"ETH": Position(0.4, 100.0)}, fills=[fill("buy", "ETH", t)]) == {}
    assert state["inv"] == {"ETH": 1}


# ---- 3. state を毎回は書き換えない / 同じ気配を返し続ける ----


def test_state_and_quotes_are_untouched_on_ordinary_ticks():
    """5 秒ごとに呼ばれる。state の中身が変わると DB に書かれ、気配が変わると置き直しになる"""
    state = {}
    first = quotes(state=state)
    for i in range(1, 60):
        px = {c: BASE * (1 + 0.001 * math.sin(i)) for c in COINS}
        q = quotes(now=CLOSE + i * 5_000, state=state, BTC=50_000.0 * (1 + 0.0003 * math.sin(i / 3)), **px)
        assert q == first
    assert state == {}

    # 持っている間も同じ (約定のあった回のあとは変わらない)
    state = {"inv": {"ETH": 2, "SOL": -1}, "hit": {"ETH:buy": CLOSE - M5}}
    held = {"ETH": Position(0.8, 100.0), "SOL": Position(-0.4, 100.0)}
    before = json.dumps(state)
    for i in range(60):
        quotes(now=CLOSE + i * 5_000, state=state, holdings=held)
    assert json.dumps(state) == before


# ---- 4. 大きさと歯止めは元と同じ ----


def test_size_stops_and_strategy_params_equal_the_original():
    assert BOT.deploy == ("paper",) and BOT.interval == 5
    assert (BOT.timeframe, BOT.lookback, BOT.capital, BOT.leverage, BOT.risk) == (ORIG.timeframe, ORIG.lookback, ORIG.capital, ORIG.leverage, ORIG.risk)
    assert dict(BOT.instruments) == dict(ORIG.instruments) and list(BOT.instruments) == list(ORIG.instruments)
    assert {k: v for k, v in P.items() if k != "shift_step_bps"} == ORIG.params
    assert (mod.FEES, mod.MAINTENANCE, mod.INV_GUARD, mod.COINS, mod.LEAD) == (orig.FEES, orig.MAINTENANCE, orig.INV_GUARD, orig.COINS, orig.LEAD)
    # 中心のずらしを更新する幅は 0 より大きい (0 だと BTC が動くたびに全部置き直し)。見送りの閾値より大きくはしない
    assert 0 < P["shift_step_bps"] <= P["btc_skip_bps"]
    assert build.live_errors(BOT) == [] and build.price_errors(BOT) == []
    assert all("live にできません" in e for e in build.live_errors(BOT.with_settings(deploy=("paper", "live"))))


# ---- 5. 高頻度の経路 (tbf.worker.fast) を通す ----


class FakeHyperliquid:
    """5 分足は終値が上下に振れるだけ (BTC は動かない)。いまの値段はテストから差し替える"""

    def __init__(self):
        self.px = {}
        self.fail_recent = False
        self.recent_calls = 0

    async def prices(self, symbols):
        return {s: self.px[s] for s in symbols}

    async def recent(self, symbol, timeframe, count, now):
        self.recent_calls += 1
        if self.fail_recent:
            raise RuntimeError("HTTP 429")
        last = now // M5 * M5 - M5
        if symbol == "BTC":
            return [Candle(last - i * M5, 50_000, 50_000, 50_000, 50_000) for i in range(count - 1, -1, -1)]
        out = []
        for i in range(count - 1, -1, -1):
            t = last - i * M5
            c = 100.0 * math.exp(0.001 * ((t // M5) % 2))
            o = 100.0 * math.exp(0.001 * ((t // M5 - 1) % 2))
            out.append(Candle(t, o, max(o, c), min(o, c), c))
        return out

    async def history(self, symbol, timeframe, start, end):
        return []

    async def funding(self, symbol, start, end):
        return []


class NoHttp:
    async def request(self, method, url, headers=None, body=None):
        return 204, ""


async def test_fast_loop_rests_quotes_fills_once_per_bar_and_reacts_to_btc_within_a_tick():
    db = SqliteDB()
    for f in sorted((ROOT / "migrations").glob("*.sql")):
        db.migrate(f.read_text())
    hl = FakeHyperliquid()
    app = App([BOT], Settings(mode="paper"), db, NoHttp(), {"hyperliquid": hl}, build="t")
    assert [b.id for b in app.fast_bots] == [BOT_ID]
    start = 1_800_000_000_000 // M5 * M5 + 30_000  # 5 分足が確定した 30 秒後
    base = (await hl.recent("ETH", "5m", 1, start))[-1].close
    sigma = mod.sigma_of([c.close for c in await hl.recent("ETH", "5m", N, start)], P["sigma_bars"])
    bid, ask = mod.quote_prices(base, sigma, 0.0, P)
    hl.px = {**{c: base for c in COINS}, "BTC": 50_000.0}
    hl.recent_calls = 0

    async def tick(ms, **px):
        hl.px.update(px)
        await app.fast_scheduled(start + ms, app.fast_bots)
        row = (await db.query("SELECT * FROM bot_state WHERE bot_id=?", (BOT_ID,)))[0]
        return dict(app.fast_cache[BOT_ID].resting), json.loads(row["strategy_state"]), row["account_version"]

    resting, state, v0 = await tick(0)
    both = {(c, s): Resting(bid if s == "buy" else ask, 40.0, P["through_bps"]) for c in COINS for s in ("buy", "sell")}
    assert resting == both and state == {}

    # 何も起きない回: 置いたまま、DB の口座も書かない
    resting, state, v = await tick(5_000, ETH=base * 1.0005, BTC=50_010.0)
    assert resting == both and state == {} and v == v0

    # ETH が買い指値を突き抜けた: その回に指値の値段で約定し、在庫を数える
    resting, state, v = await tick(10_000, ETH=bid * 0.999)
    (f,) = await db.query("SELECT * FROM fills")
    assert (f["instrument"], f["side"], f["reason"]) == ("ETH", "buy", "quote")
    assert f["price"] == bid and f["qty"] * f["price"] == pytest.approx(40.0) and f["fee"] == pytest.approx(0.006)
    period = start // M5 * M5
    assert state == {"inv": {"ETH": 1}, "hit": {"ETH:buy": period}} and v == v0 + 1
    assert set(resting) == set(both) - {("ETH", "buy")}

    # 値段が戻っても、同じ足のあいだは買いを置き直さない (1 足に 1 回)。state も書かない
    resting, state, v = await tick(15_000, ETH=base)
    assert set(resting) == set(both) - {("ETH", "buy")} and v == v0 + 1

    # BTC が +10bps: 見送りの閾値にも、中心を動かす幅 (15bps) にも届かない。置いたまま、書き込みなし
    resting, _, v = await tick(20_000, BTC=50_000.0 * math.exp(0.001))
    assert resting == {k: o for k, o in both.items() if k != ("ETH", "buy")} and v == v0 + 1

    # BTC が +20bps: 次の回で売りが全部消える。買いは 20 × btc_beta = 10bps 上に置き直し (state に 1 回書く)
    resting, state, v = await tick(25_000, BTC=50_000.0 * math.exp(0.002))
    assert {s for _, s in resting} == {"buy"} and set(resting) == {(c, "buy") for c in COINS if c != "ETH"}
    assert resting[("SOL", "buy")].price == pytest.approx(bid * 1.001, rel=1e-9)
    assert state["shift"] == [period, pytest.approx(0.002)] and v == v0 + 2
    # +20bps のまま: 置いたまま、書き込みなし
    again, _, v = await tick(30_000)
    assert again == resting and v == v0 + 2
    # BTC が戻る: 売りも戻る
    resting, _, _ = await tick(35_000, BTC=50_000.0)
    assert resting == {k: o for k, o in both.items() if k != ("ETH", "buy")}
    assert hl.recent_calls == 5  # 足を取ったのは最初の回だけ (5 銘柄 × 1 回)

    # 次の足: 買いも出す
    resting, state, _ = await tick(M5, ETH=100.0 * math.exp(0.0005), LINK=100.0 * math.exp(0.0005), AVAX=100.0 * math.exp(0.0005), SOL=100.0 * math.exp(0.0005))
    assert set(resting) == set(both) and state["inv"] == {"ETH": 1}

    # その次の足で取り直しに失敗: 古い足のままなので、気配は全部引っ込める
    hl.fail_recent = True
    resting, _, _ = await tick(2 * M5)
    assert resting == {}
    errors = [e["message"] for e in await db.query("SELECT * FROM events WHERE level='error'")]
    assert len(errors) == 1 and "古い足のまま" in errors[0]
    assert len(await db.query("SELECT * FROM fills")) == 1
