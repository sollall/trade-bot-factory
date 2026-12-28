"""戦略に見えるファンディングが、バックテストと paper の Worker で同じであること (Hyperliquid)。

Hyperliquid の記録時刻は毎時の少し後で、Worker は tick の予定時刻を endTime にして取るので、
判断時刻ちょうどの分は戦略に見えない。バックテストは tbf/backtest/engine.py の
FUNDING_HIDDEN_AT_DECISION でこれに合わせている。Worker の取得の仕方を変えたらここが落ちる。

Hyperliquid の代役は HTTP の層に置き、本物の HyperliquidMarket (endTime の指定と時刻の丸め) を通す。
代役は本物と同じく「記録時刻 (毎時 + ずれ) が startTime〜endTime に入る記録」だけ返す。通信はしない。
"""

import dataclasses
import json
from pathlib import Path

import pytest

import tbf
from tbf.backtest.data import load_bot_data
from tbf.backtest.engine import backtest_async
from tbf.core.types import HOUR, TIMEFRAME_MS, Candle, FundingPoint
from tbf.market.hyperliquid import HyperliquidMarket
from tbf.registry import load_bot
from tbf.worker.app import App, Settings
from tbf.worker.db import SqliteDB

import sample_bots

ROOT = Path(tbf.__file__).resolve().parent.parent
T0 = 1_767_225_600_000  # 2026-01-01


def apr_to_rate(apr: float) -> float:
    """年率 (%) -> 1 時間あたりのファンディング率"""
    return apr / (24 * 365 * 100)


class FakeHL:
    """Hyperliquid info API の代役。funding は {毎時の時刻: 率}、記録時刻はその offset_ms 後"""

    def __init__(self, bars, tf, funding, offset_ms):
        self.bars, self.tf, self.funding, self.offset_ms = bars, tf, funding, offset_ms
        self.now = 0

    def price(self):
        cur = [c for c in self.bars if c.time <= self.now]
        return cur[-1].open if cur[-1].time == self.now else cur[-1].close

    async def request(self, method, url, headers=None, body=None):
        req = json.loads(body)
        if req["type"] == "allMids":
            return 200, json.dumps({"BTC": str(self.price())})
        if req["type"] == "candleSnapshot":
            q = req["req"]
            rows = [
                {"t": c.time, "o": str(c.open), "h": str(c.high), "l": str(c.low), "c": str(c.close), "v": "1"}
                for c in self.bars
                if q["startTime"] <= c.time <= q["endTime"]
            ]
            return 200, json.dumps(rows[:5000])
        if req["type"] == "fundingHistory":
            rows = [
                {"coin": "BTC", "fundingRate": repr(r), "premium": "0", "time": t + self.offset_ms}
                for t, r in sorted(self.funding.items())
                if req["startTime"] <= t + self.offset_ms <= req["endTime"]
            ]
            return 200, json.dumps(rows[:500])
        return 400, "bad"


class FakeSpot:
    """現物の価格の取得元の代役 (見本の現物レッグ用)。HL と同じ足を返す"""

    def __init__(self, hl):
        self.hl = hl

    async def prices(self, symbols):
        return {s: self.hl.price() for s in symbols}

    async def recent(self, symbol, timeframe, count, now):
        return [c for c in self.hl.bars if c.time + self.hl.tf <= now][-count:]

    async def history(self, symbol, timeframe, start, end):
        return [c for c in self.hl.bars if start <= c.time and c.time + self.hl.tf <= end]

    async def funding(self, symbol, start, end):
        return []


def make_db():
    db = SqliteDB()
    for f in sorted((ROOT / "migrations").glob("*.sql")):
        db.migrate(f.read_text())
    return db


async def both(bot, bars, funding, offset_ms):
    """同じ元データを (1) バックテスト (過去をまとめて取る) (2) paper の Worker (足ごとに tick) に流す"""
    tf = TIMEFRAME_MS[bot.timeframe]
    hl = FakeHL(bars, tf, funding, offset_ms)
    markets = {"hyperliquid": HyperliquidMarket(hl), "coinbase": FakeSpot(hl)}
    start, end = bars[0].time, bars[-1].time + tf
    data, fund = await load_bot_data(bot, start, end, cache_dir=None, markets=markets)
    r = await backtest_async(bot, data, fund)
    bt = [(f.time, f.instrument, f.side, f.qty) for f in r.fills]

    db = make_db()
    app = App([dataclasses.replace(bot, deploy=["paper"])], Settings(mode="paper"), db, hl, markets)
    for c in bars[bot.lookback :]:
        hl.now = c.time
        await app.scheduled("* * * * *", c.time)
    rows = await db.query("SELECT time, instrument, side, qty FROM fills ORDER BY rowid")
    errors = [e for e in await db.query("SELECT * FROM events") if e["level"] in ("warn", "error")]
    paper = [(x["time"], x["instrument"], x["side"], x["qty"]) for x in rows]
    return bt, paper, errors


def orders(fills):
    return sorted((t, a, s) for t, a, s, _ in fills)


# ---- 遮断器: 旧 btc_carry_breaker の遮断・復帰時刻をテスト用の見本で検証する ----


def breaker_strategy(ctx):
    apr = ctx.funding_apr("perp", 72)
    if apr is not None:
        if apr < -25:
            ctx.state["breaker_open"] = True
        elif apr >= -10:
            ctx.state["breaker_open"] = False
    if ctx.state.get("breaker_open"):
        return {} if ctx.holding("perp").qty else None
    return sample_bots.hedged_strategy(ctx)


def breaker_data():
    aprs = [5.0] * 100 + [-40.0] * 100 + [0.0] * 100
    bars = [Candle(T0 + i * HOUR, 100.0, 100.0, 100.0, 100.0) for i in range(len(aprs))]
    funding = {T0 + (i + 1) * HOUR: apr_to_rate(a) for i, a in enumerate(aprs)}
    return bars, funding


async def test_breaker_trips_and_restores_at_the_same_hours_in_backtest_and_paper():
    bars, funding = breaker_data()
    bot = sample_bots.domestic_carry.with_settings(strategy=breaker_strategy)
    bt, paper, errors = await both(bot, bars, funding, offset_ms=16)
    assert errors == []
    assert paper
    assert orders(bt) == orders(paper)
    assert sorted({(t - T0) // HOUR for t, *_ in paper}) == [1, 149, 255]
    for (_, _, _, q1), (_, _, _, q2) in zip(sorted(bt), sorted(paper)):
        assert q1 == pytest.approx(q2, rel=1e-3)


# ---- 絞り (btc_trend_funding_throttle): 判断時刻ちょうどの 1 件だけが大きい ----


def throttle_data():
    tf = 4 * HOUR
    n_flat, n_after = 205, 4
    bars = [Candle(T0 + i * tf, 100.0, 100.0, 100.0, 100.0) for i in range(n_flat)]
    bars.append(Candle(T0 + n_flat * tf, 100.0, 101.0, 100.0, 101.0))  # 高値抜け
    bars += [Candle(T0 + (n_flat + 1 + i) * tf, 101.0, 101.0, 101.0, 101.0) for i in range(n_after)]
    decide = T0 + (n_flat + 1) * tf  # 高値抜けの足が確定する時刻
    funding = {T0 + h * HOUR: 0.0 for h in range(1, len(bars) * 4 + 1)}
    funding[decide] = 35.0 * 72 / (24 * 365 * 100)  # この 1 件が見えると 72 時間平均が年率 35% になる
    return bars, funding, decide


async def test_throttle_sizes_the_entry_the_same_in_backtest_and_paper():
    bars, funding, decide = throttle_data()
    bt, paper, errors = await both(load_bot("btc_trend_funding_throttle"), bars, funding, offset_ms=16)
    assert errors == []
    assert paper
    assert sorted((t, s) for t, _, s, _ in bt) == sorted((t, s) for t, _, s, _ in paper)
    # 建てる約定 (判断時刻の 1 件は見えないので絞らない) は数量まで一致。後の約定は数量を比べない
    assert bt[0][0] == paper[0][0] == decide
    assert bt[0][3] == pytest.approx(paper[0][3], rel=1e-9)


async def test_zero_offset_record_is_visible_to_paper_only():
    """記録時刻がちょうど毎時のとき、paper には見えるがバックテストは外す (近似の限界の記録)。

    Worker は tick の予定時刻を endTime にして取るので、記録時刻がちょうど判断時刻の 1 件は窓に入り、
    72 時間平均が年率 35% になって建てる数量が絞られる。バックテストは Hyperliquid の判断時刻ちょうどの
    記録を一律に外すので絞らない。実データでずれ 0ms の記録はまれなので、この差は残す。
    """
    bars, funding, decide = throttle_data()
    bt, paper, _ = await both(load_bot("btc_trend_funding_throttle"), bars, funding, offset_ms=0)
    assert bt[0][0] == paper[0][0] == decide
    assert paper[0][3] < bt[0][3]


# ---- ほかの取得元: 判断時刻ちょうどの記録は今までどおり戦略に渡る ----


async def test_other_venues_still_see_the_record_at_decision_time():
    hl_bot = load_bot("btc_trend_funding_throttle")
    inst = hl_bot.instruments["perp"]
    assert inst.price_venue == "hyperliquid"
    # 同じ先物の価格・ファンディングの取得元だけを OKX に差し替える (手数料などはそのまま)
    okx_bot = dataclasses.replace(
        hl_bot, instruments={"perp": dataclasses.replace(inst, price_source=("okx", "BTC-USDT-SWAP"))}
    )
    bars, funding, decide = throttle_data()
    fund = {"perp": [FundingPoint(t, r, 0.0) for t, r in sorted(funding.items())]}

    hl = await backtest_async(hl_bot, {"perp": bars}, fund)
    okx = await backtest_async(okx_bot, {"perp": bars}, fund)

    # OKX には判断時刻ちょうどの 1 件が渡るので、同じ足で建てても数量が絞られる
    assert hl.fills[0].time == okx.fills[0].time == decide
    assert okx.fills[0].qty < hl.fills[0].qty
