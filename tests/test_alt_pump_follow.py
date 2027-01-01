"""急騰通知に乗る bot (bots/alt_pump_follow) と、その土台: 通知の受け口・戦略への受け渡し・OKX の価格取得"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tbf.core.types import TIMEFRAME_MS, Candle
from tbf.market.okx import OkxMarket
from tbf.registry import load_bot
from tbf.server.__main__ import handle_conn
from tbf.worker.app import App, Settings
from tbf.worker.db import SqliteDB
from tbf.worker.signals import base_symbol, parse_signal

ROOT = Path(__file__).resolve().parent.parent
TF = TIMEFRAME_MS["15m"]
DAY = TIMEFRAME_MS["1d"]
NOW = 1_800_000_000_000 // DAY * DAY + 12 * 3_600_000  # 日足の途中 (UTC 12:00)
D0 = NOW // DAY * DAY  # いま進行中の日足の始まり
BOT_ID = "alt_pump_follow"
URL = f"https://w/api/signals/{BOT_ID}"


class FakeMarket:
    """全銘柄 1.0 から始まる。値段は px、日足の終値は closes ({銘柄: {足の始まり: 終値}}。無い日は 1.0) で動かす"""

    def __init__(self):
        self.px: dict[str, float] = {}
        self.closes: dict[str, dict[int, float]] = {}
        self.gone: set[str] = {sym("NOSUCHCOIN")}  # 取引所に無い (値段が返らない) 銘柄
        self.no_candles: set[str] = set()  # 足とファンディングの取得が失敗する銘柄
        self.funding_calls: list[str] = []
        self.on_prices = None  # 値段を取っている最中に起こすこと
        self.lag_until = 0  # この時刻までは、確定したばかりの足をまだ返さない

    async def prices(self, symbols):
        if self.on_prices:
            await self.on_prices()
        return {s: self.px.get(s, 1.0) for s in symbols if s not in self.gone}

    async def recent(self, symbol, timeframe, count, now):
        if symbol in self.no_candles:
            raise RuntimeError("okx candles down")
        cur = now // DAY * DAY - (DAY if now < self.lag_until else 0)
        out = []
        for i in range(count, 0, -1):
            c = self.closes.get(symbol, {}).get(cur - i * DAY, 1.0)
            out.append(Candle(cur - i * DAY, c, c, c, c))
        return out

    async def history(self, symbol, timeframe, start, end):
        return []

    async def funding(self, symbol, start, end):
        self.funding_calls.append(symbol)
        if symbol in self.no_candles:
            raise RuntimeError("okx funding down")
        return []


class NoHttp:
    async def request(self, method, url, headers=None, body=None):
        return 204, ""


def make_app(market=None, **settings):
    db = SqliteDB()
    for f in sorted((ROOT / "migrations").glob("*.sql")):
        db.migrate(f.read_text())
    # 今は deploy から外してある (動かしていない)。ここでは paper に出したとして確かめる
    app = App([replace(load_bot(BOT_ID), deploy=("paper",))], Settings(mode="paper", **settings), db, NoHttp(), {"okx": market or FakeMarket()}, build="abc")
    return app, db


async def holdings(db):
    row = (await db.query("SELECT portfolio FROM bot_state WHERE bot_id=?", (BOT_ID,)))[0]
    return {a: {"qty": q, "avg_price": px} for a, (q, px) in json.loads(row["portfolio"])["positions"].items()}


async def fills(db):
    return await db.query("SELECT side, instrument, price, reason FROM fills ORDER BY id")


# ---- 銘柄名の読み取り ----


@pytest.mark.parametrize(
    "raw",
    ["DOGE", "doge", "DOGEUSDT", "DOGE-USDT", "DOGE-USDT-SWAP", "DOGEUSDT.P", "OKX:DOGEUSDT.P", "DOGE/USDT:USDT", "DOGE_USDT", "DOGEUSDC", "DOGEUSD", "DOGE-PERP"],
)
def test_base_symbol_reads_common_spellings(raw):
    assert base_symbol(raw) == "DOGE"


def test_base_symbol_keeps_names_that_only_look_like_a_quote():
    assert base_symbol("USDT") == "USDT" and base_symbol("1000PEPEUSDT") == "1000PEPE"
    assert base_symbol("") is None and base_symbol("???") is None


def test_parse_signal_accepts_json_text_and_query():
    assert parse_signal('{"ticker": "OKX:SUIUSDT.P", "price": 3.2}', {}) == ("SUI", {"ticker": "OKX:SUIUSDT.P", "price": 3.2})
    assert parse_signal("SOLUSDT pump +5%", {}) == ("SOL", {"text": "SOLUSDT pump +5%"})
    # 文の中の英単語を銘柄と読み違えない (PUMP・NEAR・TRUMP という銘柄がある)
    assert parse_signal("Pump alert: XRPUSDT +6% in 5m", {})[0] == "XRP"
    assert parse_signal("pump detected on OKX:SOLUSDT.P", {})[0] == "SOL"
    assert parse_signal("Near breakout (DOGE-USDT-SWAP)", {})[0] == "DOGE"
    assert parse_signal("Pump alert DOGE", {})[0] is None and parse_signal("Trump coin +8%", {})[0] is None
    assert parse_signal("PUMP", {})[0] == "PUMP" and parse_signal("PUMPUSDT up", {})[0] == "PUMP"
    assert parse_signal("", {"symbol": ["xrp"]}) == ("XRP", {})
    assert parse_signal('{"note": "no symbol"}', {})[0] is None
    assert parse_signal("", {})[0] is None


# ---- 受け口 ----


async def test_endpoint_stores_signal_and_checks_token():
    app, db = make_app(admin_token="adm", signal_token="sig")
    assert (await app.handle("POST", URL, {}, now=NOW, body='{"symbol":"DOGE"}')).status == 401
    assert (await app.handle("POST", URL + "?token=nope", {}, now=NOW, body='{"symbol":"DOGE"}')).status == 401
    res = await app.handle("POST", URL + "?token=sig", {}, now=NOW, body='{"symbol":"DOGEUSDT.P","price":1.0}')
    assert res.status == 200 and json.loads(res.body) == {"ok": True, "symbol": "DOGE", "tradable": True}
    # 管理用のトークンでも通る。OKX に無い銘柄も記録は残す
    res = await app.handle("POST", URL, {"Authorization": "Bearer adm"}, now=NOW + 1, body="NOSUCHCOINUSDT")
    assert json.loads(res.body)["tradable"] is True  # OKX にあるかどうかは、受けた時点では調べない
    rows = await db.query("SELECT symbol, consumed_at FROM signals ORDER BY id")
    assert rows == [{"symbol": "DOGE", "consumed_at": None}, {"symbol": "NOSUCHCOIN", "consumed_at": None}]
    # 通知用のトークンでは、ほかの API は開かない
    assert (await app.handle("GET", "https://w/api/events?token=sig", {}, now=NOW)).status == 401
    assert (await app.handle("POST", f"https://w/api/bots/{BOT_ID}/halt?token=sig", {}, now=NOW)).status == 401
    assert (await app.handle("GET", f"https://w/api/bots/{BOT_ID}/signals?token=adm", {}, now=NOW)).status == 200


async def test_signal_token_alone_still_closes_the_endpoint():
    app, _ = make_app(signal_token="sig")
    assert (await app.handle("POST", URL, {}, now=NOW, body="DOGE")).status == 401
    assert (await app.handle("POST", URL + "?token=bad", {}, now=NOW, body="DOGE")).status == 401
    assert (await app.handle("POST", URL + "?token=sig", {}, now=NOW, body="DOGE")).status == 200


async def test_endpoint_rejects_unknown_bot_and_unreadable_symbol():
    app, _ = make_app()
    assert (await app.handle("POST", "https://w/api/signals/nope", {}, now=NOW, body="DOGE")).status == 404
    assert (await app.handle("POST", URL, {}, now=NOW, body="")).status == 400


async def test_server_passes_the_request_body_through():
    app, db = make_app()
    server = await asyncio.start_server(lambda r, w: handle_conn(app, r, w), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        body = b'{"symbol": "SUI-USDT-SWAP"}'
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"POST /api/signals/{BOT_ID} HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()
        data = (await reader.read()).decode()
        writer.close()
    finally:
        server.close()
    assert data.startswith("HTTP/1.1 200")
    assert [r["symbol"] for r in await db.query("SELECT symbol FROM signals")] == ["SUI"]


# ---- 点灯 -> 数日見張る -> 日足で上げた翌日に入る -> 降りる ----

MIN = 60_000


def sym(c):
    return f"{c}-USDT-SWAP"


async def run(app, t):
    await app.fast_scheduled(t, app.fast_bots)


def day_close(m, c, day, close):
    """day の日足の終値を決め、いまの値段もそこへ動かす"""
    m.closes.setdefault(sym(c), {})[day] = close
    m.px[sym(c)] = close


async def skipped(db):
    st = json.loads((await db.query("SELECT strategy_state FROM bot_state"))[0]["strategy_state"])
    return [(x["symbol"], x["why"]) for x in st.get("skipped", [])]


async def test_alert_then_a_rising_day_opens_a_long_the_next_day_and_trailing_stop_closes_it():
    m = FakeMarket()
    app, db = make_app(m)
    p = app.bots[0].params
    await run(app, NOW)
    await app.handle("POST", URL, {}, now=NOW + 1000, body='{"symbol":"DOGEUSDT.P","price":1.0}')
    await run(app, NOW + MIN)
    assert (await db.query("SELECT consumed_at FROM signals"))[0]["consumed_at"] == NOW + MIN

    # 点灯した当日の足が大きく上げて終わっても、数えない (点灯より後に始まった日だけ)
    day_close(m, "DOGE", D0, 1.10)
    await run(app, D0 + DAY + MIN)
    assert await holdings(db) == {}
    # 翌日は +2% (confirm_rise に足りない)
    day_close(m, "DOGE", D0 + DAY, 1.10 * 1.02)
    await run(app, D0 + 2 * DAY + MIN)
    assert await holdings(db) == {}
    # その次の日に +6% -> 足が確定した直後 (= 翌日の始まり) に買う
    day_close(m, "DOGE", D0 + 2 * DAY, 1.10 * 1.02 * 1.06)
    await run(app, D0 + 3 * DAY - MIN)  # まだ確定していない
    assert await holdings(db) == {}
    t = D0 + 3 * DAY + MIN
    await run(app, t)
    h = await holdings(db)
    px = m.px[sym("DOGE")]
    assert list(h) == ["DOGE"] and h["DOGE"]["qty"] * px == pytest.approx(200, rel=0.01)  # 資産 1000 の 2 割
    assert "day +6.0%" in (await fills(db))[0]["reason"]

    # 上がっている間は持ち続け、比率のずれを売買しない。同じ日足で買い増しもしない
    m.px[sym("DOGE")] = px * 1.3
    await run(app, t + MIN)
    assert len(await fills(db)) == 1
    # 高値から trail_stop 下げたら、日足を待たずに降りる
    m.px[sym("DOGE")] = px * 1.3 * (1 - p["trail_stop"] + 0.01)
    await run(app, t + 2 * MIN)
    assert len(await fills(db)) == 1
    m.px[sym("DOGE")] = px * 1.3 * (1 - p["trail_stop"] - 0.01)
    await run(app, t + 3 * MIN)
    f = await fills(db)
    assert [x["side"] for x in f] == ["buy", "sell"] and "trail" in f[1]["reason"]
    assert await holdings(db) == {}

    # 降りた直後の同じ銘柄の点灯は見送る (cooldown)
    await app.handle("POST", URL, {}, now=t + 4 * MIN, body="DOGE")
    await run(app, t + 5 * MIN)
    assert (await skipped(db))[-1] == ("DOGE", "cooldown")
    assert not await db.query("SELECT * FROM events WHERE level='error'")


async def test_watch_ends_without_a_trade_when_no_day_rises():
    m = FakeMarket()
    app, db = make_app(m)
    p = app.bots[0].params
    await run(app, NOW)
    await app.handle("POST", URL, {}, now=NOW + 1000, body="SOL")
    for d in range(1, p["watch_days"] + 2):
        await run(app, D0 + d * DAY + MIN)
    assert await holdings(db) == {} and await skipped(db) == [("SOL", "no rise")]
    # 見張りが終わったあとに上げても買わない
    day_close(m, "SOL", D0 + (p["watch_days"] + 1) * DAY, 1.2)
    await run(app, D0 + (p["watch_days"] + 2) * DAY + MIN)
    assert await holdings(db) == {} and await fills(db) == []


async def test_alerts_that_do_not_start_a_watch_and_position_limit():
    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)
    coins = ["SOL", "XRP", "ADA", "LINK"]
    for c in ["NOSUCHCOIN", "SOL"] + coins:  # SOL は 2 回
        await app.handle("POST", URL, {}, now=NOW + 1000, body=c)
    await run(app, NOW + MIN)
    # 4 銘柄とも翌日に +8% -> 建つのは max_positions まで
    for c in coins:
        day_close(m, c, D0 + DAY, 1.08)
    await run(app, D0 + 2 * DAY + MIN)
    assert sorted(await holdings(db)) == ["ADA", "SOL", "XRP"]
    # 持っている銘柄の点灯は見送る
    await app.handle("POST", URL, {}, now=D0 + 2 * DAY + 2 * MIN, body="SOL")
    await run(app, D0 + 2 * DAY + 3 * MIN)
    assert await skipped(db) == [("NOSUCHCOIN", "unknown"), ("SOL", "watching"), ("LINK", "full"), ("SOL", "held")]
    assert not await db.query("SELECT * FROM events WHERE level='error'")


async def test_time_exit_leaves_other_positions_alone():
    m = FakeMarket()
    app, db = make_app(m)
    p = app.bots[0].params
    await run(app, NOW)
    await app.handle("POST", URL, {}, now=NOW + 1000, body="SOL")
    await run(app, NOW + MIN)
    day_close(m, "SOL", D0 + DAY, 1.08)
    await run(app, D0 + 2 * DAY + MIN)  # SOL を買う
    await app.handle("POST", URL, {}, now=D0 + 3 * DAY + 12 * 60 * MIN, body="XRP")
    await run(app, D0 + 3 * DAY + 12 * 60 * MIN + MIN)
    day_close(m, "XRP", D0 + 4 * DAY, 1.08)
    await run(app, D0 + 5 * DAY + MIN)  # XRP を買う
    assert sorted(await holdings(db)) == ["SOL", "XRP"]
    # SOL だけ hold_days たつ。XRP はそのまま
    await run(app, D0 + (2 + p["hold_days"]) * DAY + 2 * MIN)
    assert list(await holdings(db)) == ["XRP"]
    f = await fills(db)
    assert [(x["side"], x["instrument"]) for x in f] == [("buy", "SOL"), ("buy", "XRP"), ("sell", "SOL")]
    assert "time" in f[2]["reason"]


async def test_does_not_buy_late_when_the_bot_was_down_at_the_daily_close():
    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)
    await app.handle("POST", URL, {}, now=NOW + 1000, body="DOGE")
    await run(app, NOW + MIN)
    day_close(m, "DOGE", D0 + DAY, 1.08)
    # 上げた日の確定から 12 時間、bot が動いていなかった
    await run(app, D0 + 2 * DAY + 12 * 60 * MIN)
    assert await holdings(db) == {} and await skipped(db) == [("DOGE", "late")]
    # 見張りは続く。次の日も上げたが、買う時点で終値より大きく上にいるので見送る
    day_close(m, "DOGE", D0 + 2 * DAY, 1.08 * 1.06)
    m.px[sym("DOGE")] = 1.08 * 1.06 * 1.10
    await run(app, D0 + 3 * DAY + MIN)
    assert await holdings(db) == {} and (await skipped(db))[-1] == ("DOGE", "chase")
    # その次の日の上げで買う
    day_close(m, "DOGE", D0 + 3 * DAY, 1.08 * 1.06 * 1.06)
    await run(app, D0 + 4 * DAY + MIN)
    assert list(await holdings(db)) == ["DOGE"]


async def test_watch_length_is_counted_in_daily_bars_whenever_the_alert_arrives():
    """日中に点灯しても、足の始まりに点灯しても、見るのは点灯のあとに始まった watch_days 本"""
    for alert_at in (D0 + 5000, NOW):
        m = FakeMarket()
        app, db = make_app(m)
        n = app.bots[0].params["watch_days"]
        await run(app, alert_at - 1000)
        await app.handle("POST", URL, {}, now=alert_at, body="DOGE")
        await run(app, alert_at + MIN)
        first = D0 if alert_at < D0 + 3_600_000 else D0 + DAY  # 数え始める日足
        for i in range(n - 1):
            await run(app, first + (i + 1) * DAY + MIN)
        assert await skipped(db) == []
        # watch_days 本目の上げは買う
        day_close(m, "DOGE", first + (n - 1) * DAY, 1.08)
        await run(app, first + n * DAY + MIN)
        assert list(await holdings(db)) == ["DOGE"], alert_at


async def test_waits_for_the_new_daily_bar_when_the_exchange_is_slow_to_publish_it():
    """確定直後に取引所がまだ新しい足を返さなくても、その日の判断を飛ばさない"""
    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)
    await app.handle("POST", URL, {}, now=NOW + 1000, body="DOGE")
    await run(app, NOW + MIN)
    day_close(m, "DOGE", D0 + DAY, 1.08)
    close = D0 + 2 * DAY
    m.lag_until = close + 30_000
    await run(app, close + 5000)  # まだ古い足しか返らない
    assert await holdings(db) == {}
    await run(app, close + MIN)
    assert list(await holdings(db)) == ["DOGE"]
    assert not await db.query("SELECT * FROM events WHERE level='error'")


async def test_gives_up_waiting_for_a_late_bar_but_leaves_a_warning():
    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)
    close = D0 + DAY
    m.lag_until = close + 10 * MIN
    await run(app, close + MIN)
    assert not await db.query("SELECT * FROM events WHERE level='warn'")  # まだ待っている
    await run(app, close + 3 * MIN)
    assert len(await db.query("SELECT * FROM events WHERE level='warn' AND message LIKE '%確定足%'")) == 1


async def test_halted_bot_keeps_alerts_and_starts_watching_after_resume():
    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)
    await app.handle("POST", f"https://w/api/bots/{BOT_ID}/halt", {}, now=NOW + 1000)
    await app.handle("POST", URL, {}, now=NOW + 2000, body="DOGE")
    await run(app, NOW + MIN)
    assert (await db.query("SELECT consumed_at FROM signals"))[0]["consumed_at"] is None
    # 翌日に再開。見張りは「届いた時刻」から数えるので、その日 (点灯より後に始まった日) の上げで買う
    await app.handle("POST", f"https://w/api/bots/{BOT_ID}/resume", {}, now=D0 + DAY + 60 * MIN)
    await run(app, D0 + DAY + 61 * MIN)
    day_close(m, "DOGE", D0 + DAY, 1.08)
    await run(app, D0 + 2 * DAY + MIN)
    assert list(await holdings(db)) == ["DOGE"]


# ---- 銘柄を絞らない (Bot.any_instrument) ----


async def test_any_listed_coin_is_watched_bought_and_closed():
    m = FakeMarket()
    app, db = make_app(m)
    assert "WIF" not in app.bots[0].instruments
    await run(app, NOW)
    res = await app.handle("POST", URL, {}, now=NOW + 1000, body="WIFUSDT.P")
    assert json.loads(res.body)["tradable"] is True
    await run(app, NOW + MIN)
    day_close(m, "WIF", D0 + DAY, 1.08)
    t = D0 + 2 * DAY + MIN
    await run(app, t)
    assert list(await holdings(db)) == ["WIF"]
    # 画面・API・メトリクスも、一覧に無い銘柄の持ち高を数える
    m.px[sym("WIF")] = 1.08 * 1.1
    await run(app, t + MIN)
    api = json.loads((await app.handle("GET", f"https://w/api/bots/{BOT_ID}", {}, now=t + MIN)).body)
    assert api["any_symbol"] and api["equity"] > 1015
    assert "WIF-USDT-SWAP" in (await app.handle("GET", f"https://w/bots/{BOT_ID}", {}, now=t + MIN)).body
    assert 'instrument="WIF-USDT-SWAP:perp@okx"' in (await app.handle("GET", "https://w/metrics", {}, now=t + MIN)).body
    # 手動の停止でも手仕舞える
    await app.handle("POST", f"https://w/api/bots/{BOT_ID}/halt?flatten=true", {}, now=t + 2 * MIN)
    assert await holdings(db) == {}
    assert not await db.query("SELECT * FROM events WHERE level='error'")


async def _hold(m, coins):
    """coins を買った状態の app。最後に動かした時刻も返す"""
    app, db = make_app(m)
    await run(app, NOW)
    for c in coins:
        await app.handle("POST", URL, {}, now=NOW + 1000, body=c)
    await run(app, NOW + MIN)
    for c in coins:
        day_close(m, c, D0 + DAY, 1.08)
    await run(app, D0 + 2 * DAY + MIN)
    assert sorted(await holdings(db)) == sorted(coins)
    return app, db, D0 + 2 * DAY + MIN


async def test_a_delisted_holding_does_not_block_the_stops_of_the_others():
    m = FakeMarket()
    app, db, t = await _hold(m, ["WIF", "BONK"])
    m.gone.add(sym("WIF"))
    m.px[sym("BONK")] = 1.08 * 0.8
    await run(app, t + MIN)
    await run(app, t + 2 * MIN)
    assert list(await holdings(db)) == ["WIF"]
    warns = await db.query("SELECT message FROM events WHERE level='warn'")
    assert len(warns) == 1 and "WIF" in warns[0]["message"]  # 毎分は知らせない
    assert not await db.query("SELECT * FROM events WHERE level='error'")


async def test_broken_candles_of_one_coin_do_not_block_stops_even_after_a_restart():
    m = FakeMarket()
    app, db, t = await _hold(m, ["WIF", "BONK"])
    m.no_candles.add(sym("WIF"))
    app.fast_cache.clear()  # 再起動と同じ (足を持っていない)
    t += 10 * MIN
    m.px[sym("BONK")] = 1.08 * 0.8
    await run(app, t)
    assert list(await holdings(db)) == ["WIF"]
    assert not await db.query("SELECT * FROM events WHERE level='error'")


async def test_alert_arriving_while_prices_are_fetched_is_kept_for_the_next_round():
    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)

    async def alert():
        m.on_prices = None
        await app.handle("POST", URL, {}, now=NOW + MIN, body="WIF")

    m.on_prices = alert
    await run(app, NOW + MIN)
    assert await skipped(db) == []
    await run(app, NOW + 2 * MIN)
    st = json.loads((await db.query("SELECT strategy_state FROM bot_state"))[0]["strategy_state"])
    assert list(st["watch"]) == ["WIF"] and await skipped(db) == []


async def test_only_relevant_coins_are_fetched():
    m = FakeMarket()
    app, db, t = await _hold(m, ["WIF"])
    await app.handle("POST", URL, {}, now=t + 1000, body="BONK")
    await run(app, t + MIN)
    m.funding_calls.clear()
    await run(app, D0 + 3 * DAY + MIN)
    # 主銘柄 (SOL) と持っている銘柄だけ。見張っているだけの BONK は取らない
    assert m.funding_calls == [sym("SOL"), sym("WIF")]


# ---- OKX の価格取得 ----


class OkxHttp:
    """OKX と同じ形で返す: 足は新しい順・after より古いもの・進行中の足は confirm=0"""

    def __init__(self, now):
        self.now = now
        self.calls = []

    async def request(self, method, url, headers=None, body=None):
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.calls.append((u.path, q))
        if u.path.endswith("/market/tickers"):
            rows = [{"instId": "DOGE-USDT-SWAP", "last": "0.1"}, {"instId": "SOL-USDT-SWAP", "last": "150"}, {"instId": "X-USDT-SWAP", "last": ""}]
            return 200, json.dumps({"code": "0", "data": rows})
        if u.path.endswith("/market/history-candles"):
            assert q["bar"] == "15m"
            t = (int(q["after"]) - 1) // TF * TF
            rows = []
            while len(rows) < int(q["limit"]) and t >= 0:
                rows.append([str(t), "1", "3", "0.5", "2", "10", "1000", "2000", "0" if t + TF > self.now else "1"])
                t -= TF
            return 200, json.dumps({"code": "0", "data": rows})
        if u.path.endswith("/public/funding-rate-history"):
            h8 = 8 * 3_600_000
            t = (int(q["after"]) - 1) // h8 * h8
            rows = []
            while len(rows) < 2 and t > 0:  # 小さく刻んで、さかのぼりを確かめる
                rows.append({"fundingTime": str(t), "fundingRate": "0.0001", "realizedRate": "0.0002"})
                t -= h8
            return 200, json.dumps({"code": "0", "data": rows})
        return 200, json.dumps({"code": "51001", "msg": "Instrument ID does not exist", "data": []})


async def test_okx_prices_candles_and_funding():
    http = OkxHttp(NOW)
    m = OkxMarket(http, funding_gap_sec=0)
    assert await m.prices(["DOGE-USDT-SWAP", "SOL-USDT-SWAP", "X-USDT-SWAP", "NOPE-USDT-SWAP"]) == {"DOGE-USDT-SWAP": 0.1, "SOL-USDT-SWAP": 150.0}
    assert len(http.calls) == 1 and http.calls[0][1] == {"instType": "SWAP"}

    last_closed = NOW // TF * TF - TF
    bars = await m.recent("DOGE-USDT-SWAP", "15m", 3, NOW)
    assert [c.time for c in bars] == [last_closed - 2 * TF, last_closed - TF, last_closed]  # 古い順・進行中の足は無い
    assert (bars[-1].open, bars[-1].high, bars[-1].low, bars[-1].close, bars[-1].volume) == (1, 3, 0.5, 2, 1000)

    # 1 回 300 本を超える範囲は、さかのぼって取り切る
    start = last_closed - 700 * TF
    hist = await m.history("DOGE-USDT-SWAP", "15m", start, NOW)
    assert len(hist) == 701 and hist[0].time == start and hist[-1].time == last_closed
    assert all(b.time - a.time == TF for a, b in zip(hist, hist[1:]))

    h8 = 8 * 3_600_000
    end = NOW // h8 * h8
    fs = await m.funding("DOGE-USDT-SWAP", end - 5 * h8, end)
    assert [f.time for f in fs] == [end - i * h8 for i in range(5, -1, -1)] and fs[0].rate == 0.0002
    assert await m.funding("DOGE-USDT", 0, NOW) == []  # 現物にファンディングは無い


async def test_okx_error_code_is_raised():
    class Bad:
        async def request(self, *a, **k):
            return 200, '{"code":"50011","msg":"Too Many Requests","data":[]}'

    with pytest.raises(RuntimeError, match="50011"):
        await OkxMarket(Bad()).prices(["DOGE-USDT-SWAP"])


# ---- Grafana 用の数字 (/metrics) ----


async def test_metrics_show_signals_watches_and_skip_reasons():
    import re

    m = FakeMarket()
    app, db = make_app(m)
    await run(app, NOW)
    text = (await app.handle("GET", "https://w/metrics", {}, now=NOW)).body
    assert "tbf_bot_signals_24h" not in text and "tbf_bot_watch_started" not in text  # 通知が来るまでは何も出さない

    await app.handle("POST", URL, {}, now=NOW + 1000, body='{"symbol":"DOGEUSDT.P","price":0.123}')
    await app.handle("POST", URL, {}, now=NOW + 2000, body="NOSUCHCOIN")
    await run(app, NOW + MIN)
    text = (await app.handle("GET", "https://w/metrics", {}, now=NOW + 2 * MIN)).body
    assert 'tbf_bot_signals_24h{mode="paper",bot="alt_pump_follow"} 2' in text
    assert f'tbf_bot_signal_last_timestamp_seconds{{mode="paper",bot="alt_pump_follow"}} {(NOW + 2000) / 1000:.10g}' in text
    sig = [ln for ln in text.splitlines() if ln.startswith("tbf_signal_timestamp_seconds{")]
    assert len(sig) == 2
    assert any('symbol="DOGE"' in s and 'price="0.123"' in s and 'tradable="yes"' in s and 'delivered="yes"' in s for s in sig)
    assert any('symbol="NOSUCHCOIN"' in s for s in sig)
    assert f'tbf_bot_watch_started_timestamp_seconds{{mode="paper",bot="alt_pump_follow",symbol="DOGE",bars="0"}} {(NOW + 1000) / 1000:.10g}' in text
    assert re.search(r'tbf_bot_skip_timestamp_seconds\{mode="paper",bot="alt_pump_follow",symbol="NOSUCHCOIN",why="unknown"\} ', text)

    # 点灯より後に始まった日足が 1 本確定すると、見た日足の本数が進む。24 時間の件数は 0 に戻る
    await run(app, D0 + 2 * DAY + MIN)
    text = (await app.handle("GET", "https://w/metrics", {}, now=D0 + 2 * DAY + 2 * MIN)).body
    assert 'tbf_bot_signals_24h{mode="paper",bot="alt_pump_follow"} 0' in text
    assert 'symbol="DOGE",bars="1"' in text


async def test_metrics_show_the_open_position_then_the_round_trip():
    import re

    m = FakeMarket()
    app, db = make_app(m)

    async def series(name, now):
        text = (await app.handle("GET", "https://w/metrics", {}, now=now)).body
        got = [ln for ln in text.splitlines() if ln.startswith(name + "{")]
        return [(dict(re.findall(r'(\w+)="([^"]*)"', ln)), float(ln.rsplit(" ", 1)[1])) for ln in got]

    await run(app, NOW)
    await app.handle("POST", URL, {}, now=NOW + 1000, body="DOGE")
    await run(app, NOW + MIN)
    day_close(m, "DOGE", D0 + DAY, 1.10)
    t = D0 + 2 * DAY + MIN
    await run(app, t)
    px = m.px[sym("DOGE")]
    m.px[sym("DOGE")] = px * 1.05
    await run(app, t + MIN)
    (opened,) = await series("tbf_bot_position_opened_timestamp_seconds", t + MIN)
    assert opened[1] == t / 1000 and opened[0]["instrument"] == str(app.bots[0].instrument("DOGE"))
    (ret,) = await series("tbf_bot_position_return_ratio", t + MIN)
    assert ret[1] == pytest.approx(px * 1.05 / float(opened[0]["entry"]) - 1, abs=1e-4)
    assert await series("tbf_trade_closed_timestamp_seconds", t + MIN) == []

    m.px[sym("DOGE")] = px * 0.5
    await run(app, t + 2 * MIN)
    assert await series("tbf_bot_position_opened_timestamp_seconds", t + 2 * MIN) == []
    ((lab, closed),) = await series("tbf_trade_closed_timestamp_seconds", t + 2 * MIN)
    buy, sell = await fills(db)
    assert closed == (t + 2 * MIN) / 1000 and lab["opened_ms"] == str(t) and lab["entry"] == opened[0]["entry"]
    assert float(lab["exit"]) == pytest.approx(sell["price"], rel=1e-5)
    # 損益は口座の現金の増減と同じ (ファンディングなし)
    cash = sum(json.loads((await db.query("SELECT portfolio FROM bot_state"))[0]["portfolio"])["cash"].values())
    assert float(lab["pnl"]) == pytest.approx(cash - app.bots[0].capital)
    assert float(lab["ret"]) == pytest.approx(float(lab["pnl"]) / (float(lab["qty"]) * buy["price"]))


async def test_metrics_watch_end_matches_when_the_bot_really_stops_watching():
    """/metrics の「見張りの終わり」(Grafana の残り時間) が、bot が実際にやめる時刻と、どの日に見ても同じ"""

    async def end(app, t):
        text = (await app.handle("GET", "https://w/metrics", {}, now=t)).body
        got = [ln for ln in text.splitlines() if ln.startswith("tbf_bot_watch_ends_timestamp_seconds{")]
        assert len(got) <= 1
        return float(got[0].rsplit(" ", 1)[1]) * 1000 if got else None

    for alert_at in (D0 + 5000, D0 + 2 * 3_600_000, NOW):
        app, db = make_app(FakeMarket())
        n = app.bots[0].params["watch_days"]
        await run(app, alert_at - 1000)
        await app.handle("POST", URL, {}, now=alert_at, body="DOGE")
        await run(app, alert_at + MIN)
        want = (D0 if alert_at < D0 + 3_600_000 else D0 + DAY) + n * DAY
        t = alert_at + MIN
        while t < want:
            await run(app, t)
            assert await end(app, t) == want, (alert_at, t)
            t = t // DAY * DAY + DAY + MIN  # 次の日足が確定した直後
        await run(app, want - MIN)
        assert await skipped(db) == [] and await end(app, want - MIN) == want
        await run(app, want + MIN)
        assert await skipped(db) == [("DOGE", "no rise")] and await end(app, want + MIN) is None


def test_dashboard_panels_only_use_metrics_that_exist():
    """ダッシュボードの通知の行が、/metrics に無い名前を見ていないこと"""
    import re

    # 通知の UI は alt_pump_follow の専用ページだけに置く (ほかの bot を選んだときに見えないように)
    generic = json.loads((ROOT / "deploy/monitoring/grafana/dashboards/bot.json").read_text())
    assert "通知" not in json.dumps(generic["panels"], ensure_ascii=False)
    d = json.loads((ROOT / "deploy/monitoring/grafana/dashboards/alt_pump_follow.json").read_text())
    panels = [p for p in d["panels"] if any("signal" in t["expr"] or "watch" in t["expr"] or "skip" in t["expr"] for t in p.get("targets", []))]
    assert len(panels) == 7 and all('bot="alt_pump_follow"' in t["expr"] for p in panels for t in p["targets"])
    names = {n for p in panels for t in p["targets"] for n in re.findall(r"tbf_[a-z0-9_]+", t["expr"])}
    src = (ROOT / "tbf/worker/ops.py").read_text()
    assert names and all(f'"{n}"' in src for n in names), names
