"""btc_fast_breakout: 1 分足の高値・安値を「いまの値段」が抜けたら入り、秒単位で損切り・トレーリング (高頻度 bot)"""

import importlib
import json
from dataclasses import replace
from pathlib import Path

from tbf.backtest.engine import backtest
from tbf.core.portfolio import Portfolio
from tbf.core.step import run_step
from tbf.core.types import Candle, Position
from tbf.registry import load_bot
from tbf.worker.app import App, Settings
from tbf.worker.db import SqliteDB

BOT_ID = "btc_fast_breakout"
ROOT = Path(__file__).resolve().parent.parent
MIN = 60_000
T0 = 1_800_000_000_000 // MIN * MIN
mod = importlib.import_module(f"bots.{BOT_ID}.bot")
BOT = load_bot(BOT_ID)
P = BOT.params

# 値幅 50 (= 5bps) の横ばい: ATR 50、高値 100025 / 安値 99975。
# 入りの線は ±0.5 ATR 外の 100050 / 99950、損切りは 4 ATR = 200、トレーリングは 6 ATR = 300、線を動かす最小幅は 1 ATR = 50
MID, HALF = 100_000.0, 25.0
N = BOT.lookback


def flat_bars(n=N, t0=T0):
    return [Candle(t0 + i * MIN, MID, MID + HALF, MID - HALF, MID) for i in range(n)]


BARS = flat_bars()
NOW = BARS[-1].time + MIN + 5_000  # 最後の足が確定した 5 秒後


def step(px, state, qty=0.0, now=NOW, bars=BARS, avg=MID, bot=BOT):
    """戦略を 1 回呼ぶ (本番と同じ run_step 経由)。state は書き換えられる"""
    pf = Portfolio(cash={"hyperliquid": 1000.0}, holdings={"main": Position(qty, avg)} if qty else {})
    return run_step(bot, now, {"main": bars}, {}, pf, {"main": px}, state, "paper")


def long_state(**kw):
    return {"side": 1, "stop": 99_860.0, "trail": 300.0, "step": 50.0, "t": NOW, "day": "2027-01-15", "n": 1, **kw}


# ---- 定義 ----


def test_bot_is_a_paper_only_fast_bot_on_hyperliquid_btc():
    assert "live" not in BOT.deploy  # 今は deploy から外してある (動かしていない)
    assert BOT.interval == 5 and BOT.timeframe == "1m"
    inst = BOT.instruments[BOT.primary]
    assert (inst.venue, inst.kind, inst.symbol) == ("hyperliquid", "perp", "BTC") and inst.price_source is None
    # テイカー 4.5bps + スリッページ 2bps (往復 13bps)
    assert inst.fees.taker_rate == 0.00045 and inst.fees.slippage_bps == 2.0
    assert BOT.lookback > max(P["entry_n"], P["atr_n"]) + 1
    assert 0 < P["size"] <= 1 and BOT.leverage == 1.0
    assert BOT.risk.max_drawdown is None and BOT.risk.max_daily_loss is not None
    assert P["trail_step_k"] > 0  # 0 だと持っている間、毎回 state を書くことになる


# ---- 部品 ----


def test_atr_is_mean_true_range_including_gaps():
    assert mod.atr(BARS, 60) == 50.0
    assert mod.atr(BARS[:60], 60) is None  # 前の足の終値が要るので n + 1 本
    gap = [Candle(T0, 100, 101, 99, 100), Candle(T0 + MIN, 110, 111, 109, 110)]
    assert mod.atr(gap, 1) == 11.0  # 高値 111 - 前の終値 100


def test_channel_uses_only_candles_closed_before_now():
    spike = BARS[:-1] + [Candle(BARS[-1].time, MID, MID + 500, MID - HALF, MID + 400)]
    # 本番: 5 秒前に確定した足は高値・安値に入る
    assert mod.channel(mod.closed_before(spike, NOW), 60) == (MID + 500, MID - HALF)
    # バックテスト: ちょうどいま確定した足 (ctx.price = その終値) は入れない。入れると終値は絶対に抜けない
    assert mod.channel(mod.closed_before(spike, spike[-1].time + MIN), 60) == (MID + HALF, MID - HALF)
    assert mod.channel(BARS[:10], 60) is None


# ---- 入り ----


def test_enters_long_when_current_price_clears_high_plus_buffer():
    s = {}
    assert step(100_050.0, s).targets is None and s == {}  # 線ちょうどは抜けていない
    r = step(100_060.0, s)
    assert r.targets == {"main": P["size"]} and r.reason.startswith("enter long")
    assert s["side"] == 1 and s["stop"] == 100_060.0 - 200 and s["trail"] == 300 and s["step"] == 50
    assert s["t"] == NOW and s["n"] == 1


def test_enters_short_when_current_price_clears_low_minus_buffer():
    s = {}
    assert step(99_950.0, s).targets is None and s == {}
    r = step(99_940.0, s)
    assert r.targets == {"main": -P["size"]} and r.reason.startswith("enter short")
    assert s["side"] == -1 and s["stop"] == 99_940.0 + 200


def test_no_entry_when_volatility_is_too_small_for_the_fees():
    quiet = [Candle(c.time, MID, MID + 5, MID - 5, MID) for c in BARS]  # ATR 10 = 1bps < min_atr_bps
    s = {}
    assert step(100_060.0, s, bars=quiet).targets is None and s == {}


def test_no_entry_on_stale_candles_or_not_enough_candles():
    s = {}
    assert step(100_060.0, s, now=NOW + 5 * MIN).targets is None  # 足の取り直しが 3 本ぶん以上止まっている
    assert step(100_060.0, s, bars=BARS[:30]).targets is None
    assert s == {}


def test_no_entry_during_cooldown_and_state_is_left_alone():
    s = {"cool": NOW + MIN}
    assert step(100_060.0, s).targets is None and s == {"cool": NOW + MIN}
    assert step(100_060.0, s, now=NOW + MIN).targets == {"main": P["size"]}  # 明けたら入る


def test_daily_entry_cap_resets_on_the_next_utc_day():
    day = mod.utc_day(NOW)
    s = {"day": day, "n": P["max_entries_per_day"]}
    assert step(100_060.0, s).targets is None and s == {"day": day, "n": P["max_entries_per_day"]}
    s = {"day": "2000-01-01", "n": P["max_entries_per_day"]}
    assert step(100_060.0, s).targets is not None and (s["day"], s["n"]) == (day, 1)


# ---- 出 ----


def test_stop_loss_exits_and_starts_cooldown():
    s = long_state()
    assert step(99_861.0, s, qty=0.005).targets is None  # 線の手前
    r = step(99_860.0, s, qty=0.005)
    assert r.targets == {"main": 0.0} and r.reason.startswith("exit: stop")
    assert "side" not in s and "stop" not in s
    assert s["cool"] == NOW + P["cooldown_min"] * MIN and s["n"] == 1  # その日の回数は残す


def test_short_stop_loss_is_above_entry():
    s = {"side": -1, "stop": 100_140.0, "trail": 300.0, "step": 50.0, "t": NOW}
    assert step(100_139.0, s, qty=-0.005).targets is None
    assert step(100_140.0, s, qty=-0.005).targets == {"main": 0.0}


def test_trailing_stop_moves_in_steps_and_never_back():
    s = long_state()
    step(100_200.0, s, qty=0.005)  # 100200 - 300 = 99900。線より 40 上 = 1 ATR 未満なので動かさない
    assert s["stop"] == 99_860.0
    step(100_400.0, s, qty=0.005)
    assert s["stop"] == 100_100.0
    step(100_430.0, s, qty=0.005)  # あと 30 しか動かせない
    assert s["stop"] == 100_100.0
    step(100_200.0, s, qty=0.005)  # 押しても線は下げない
    assert s["stop"] == 100_100.0
    r = step(100_090.0, s, qty=0.005)  # 建値 100060 より上で、引き上げた線に掛かる
    assert r.targets == {"main": 0.0}


def test_short_trailing_stop_moves_down():
    s = {"side": -1, "stop": 100_140.0, "trail": 300.0, "step": 50.0, "t": NOW}
    step(99_600.0, s, qty=-0.005)
    assert s["stop"] == 99_900.0
    step(99_800.0, s, qty=-0.005)
    assert s["stop"] == 99_900.0


def test_time_exit():
    s = long_state()
    limit = NOW + P["max_hold_min"] * MIN
    bars = flat_bars(t0=limit - N * MIN)
    assert step(100_100.0, s, qty=0.005, now=limit - 5_000, bars=bars).targets is None
    r = step(100_100.0, s, qty=0.005, now=limit, bars=bars)
    assert r.targets == {"main": 0.0} and "held" in r.reason and "cool" in s


# ---- state を毎回は書き換えない ----


def test_state_is_untouched_on_ordinary_ticks():
    """5 秒ごとに呼ばれる。中身が変わると DB に書かれるので、何も起きない回は 1 文字も変えない"""
    s = {}
    for i, px in enumerate([100_000.0, 100_020.0, 99_980.0, 100_049.0, 99_951.0]):
        assert step(px, s, now=NOW + i * 5_000).targets is None
    assert s == {}

    s = long_state()
    before = json.dumps(s, sort_keys=True)
    # 持っている間: 損切りにも掛からず、線を 1 ATR 動かせるほども進んでいない値動き
    for i, px in enumerate([100_060.0, 100_100.0, 100_000.0, 100_205.0, 99_900.0, 100_150.0]):
        assert step(px, s, qty=0.005, now=NOW + i * 5_000).targets is None
    assert json.dumps(s, sort_keys=True) == before


# ---- 記録と持ち高が食い違ったとき ----


def test_position_without_record_gets_a_stop_from_the_current_price():
    s = {}
    assert step(100_000.0, s, qty=0.005).targets is None
    assert s["side"] == 1 and s["stop"] == 100_000.0 - 200 and s["t"] == NOW
    s = {}
    step(100_000.0, s, qty=-0.005)
    assert s["side"] == -1 and s["stop"] == 100_000.0 + 200


def test_exit_is_repeated_if_the_position_is_still_there():
    s = {"cool": NOW + 10 * MIN}  # 手仕舞いを出した直後なのに持ち高が残っている
    r = step(100_000.0, s, qty=0.005)
    assert r.targets == {"main": 0.0} and s == {"cool": NOW + 10 * MIN}


def test_record_without_position_is_cleared_into_cooldown():
    s = long_state()  # リスク停止の手仕舞いなどで持ち高だけ消えた
    assert step(100_060.0, s).targets is None
    assert "side" not in s and s["cool"] == NOW + P["cooldown_min"] * MIN


# ---- バックテスト (足ごとの近似) ----


def test_backtest_enters_on_a_closing_breakout_and_stops_out():
    up = [Candle(T0 + (N + i) * MIN, MID + 80 * i, MID + 80 * (i + 1) + 5, MID + 80 * i - 5, MID + 80 * (i + 1)) for i in range(10)]
    top = up[-1].close
    down = [Candle(up[-1].time + MIN, top, top + 5, top - 600, top - 600)]
    after = [Candle(down[0].time + (i + 1) * MIN, top - 600, top - 575, top - 625, top - 600) for i in range(5)]
    r = backtest(BOT, BARS + up + down + after)
    moves = [((e.time - T0) // MIN, e.kind) for e in r.events if e.kind in ("enter", "exit")]
    # N 本目の終値 100080 が 100050 を上抜け -> 次の足の始値で買う。急落の足の終値で損切り -> 次の足の始値で売る
    assert moves == [(N + 1, "enter"), (N + 11, "exit")]
    assert [f.side for f in r.fills] == ["buy", "sell"]
    assert abs(r.fills[0].qty * r.fills[0].price / 1000 - P["size"]) < 0.01
    assert not r.final.holdings and r.count("rebalance") == 0


def test_backtest_stays_flat_in_a_range():
    r = backtest(BOT, flat_bars(300))
    assert r.fills == []


# ---- 高頻度の経路 (tbf.worker.fast) を通す ----


class FakeMarket:
    def __init__(self):
        self.price = MID

    async def prices(self, symbols):
        return {s: self.price for s in symbols}

    async def recent(self, symbol, timeframe, count, now):
        return flat_bars(count, now // MIN * MIN - count * MIN)

    async def history(self, symbol, timeframe, start, end):
        return []

    async def funding(self, symbol, start, end):
        return []


class NoHttp:
    async def request(self, method, url, headers=None, body=None):
        return 204, ""


async def test_fast_loop_enters_and_exits_within_the_minute_and_keeps_state_quiet():
    db = SqliteDB()
    for f in sorted((ROOT / "migrations").glob("*.sql")):
        db.migrate(f.read_text())
    m = FakeMarket()
    app = App([replace(BOT, deploy=("paper",))], Settings(mode="paper"), db, NoHttp(), {"hyperliquid": m}, build="t")
    assert [b.id for b in app.fast_bots] == [BOT_ID]

    async def tick(i, price):
        m.price = price
        await app.fast_scheduled(NOW + i * 5_000, app.fast_bots)
        row = (await db.query("SELECT * FROM bot_state WHERE bot_id=?", (BOT_ID,)))[0]
        return json.loads(row["portfolio"])["positions"], row["strategy_state"]

    pos, st = await tick(0, MID)
    assert pos == {} and json.loads(st) == {}
    pos, st = await tick(1, 100_060.0)  # 足の確定を待たずに、この回で買う
    assert pos["main"][0] > 0 and json.loads(st)["side"] == 1
    for i in (2, 3, 4):  # 何も起きない回は state が変わらない
        pos, later = await tick(i, 100_070.0)
        assert later == st and pos["main"][0] > 0
    pos, st = await tick(5, 99_800.0)  # 損切り。同じ 1 分の中で手仕舞う
    assert pos == {} and "side" not in json.loads(st) and json.loads(st)["cool"] > NOW
    pos, later = await tick(6, 100_060.0)  # クールダウン中は入らない
    assert pos == {} and later == st

    kinds = [e["message"].split(" ")[0] for e in await db.query("SELECT message FROM events WHERE level='info' ORDER BY id")]
    assert kinds == ["enter", "exit"]
    assert not await db.query("SELECT * FROM events WHERE level IN ('error', 'warn')")
    assert len(await db.query("SELECT * FROM fills")) == 2
