"""
bots/ の本物の bot を全部 (deploy から外して動かしていないものも、paper に出したとして)、本番と同じ組み立て (tbf.server の migration + App) で 1 tick 動かす。
通信だけを偽物にする。bot を足したら、その bot が要る価格をここの偽物にも足す。
"""

import json
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

from tbf.registry import bot_ids, load_bot
from tbf.server.__main__ import MINUTE_CRON, migrate
from tbf.worker.app import App, Settings
from tbf.worker.db import SqliteDB
from tbf.worker.runner import bots_for_mode

import sample_bots

# bot は bots/ から導出する (直書きすると bot を増やすたびに落ちる)。
# deploy=[] で止めてある bot も、コードが腐らないようにここでは paper として動かす
PAPER_BOTS = sorted(bot_ids())
HOUR = 3_600_000
NOW = 1_800_000_000_000 // HOUR * HOUR + 30_000


class FakeExchanges:
    """Coinbase・Hyperliquid・OKX の公開 API の偽物 (tbf.http.Http)"""

    async def request(self, method, url, headers=None, body=None):
        if "okx.com" in url:  # alt_pump_follow: どの USDT 無期限でも値段 1・横ばいの日足・ファンディングなし
            u = urlparse(url)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path.endswith("/market/tickers"):
                coins = load_bot("alt_pump_follow").instruments.values()
                return 200, json.dumps({"code": "0", "data": [{"instId": i.symbol, "last": "1"} for i in coins]})
            if u.path.endswith("/market/history-candles"):
                day = 24 * HOUR
                t0 = (int(q["after"]) - 1) // day * day
                rows = [
                    [str(t0 - i * day), "1", "1", "1", "1", "1", "1", "1", "1" if t0 - i * day + day <= NOW else "0"]
                    for i in range(int(q["limit"]))
                ]
                return 200, json.dumps({"code": "0", "data": rows})
            if u.path.endswith("/public/funding-rate-history"):
                return 200, json.dumps({"code": "0", "data": []})
        if "hyperliquid" in url:
            req = json.loads(body)
            cur = NOW // HOUR * HOUR
            if req["type"] == "allMids":
                return 200, json.dumps({"ETH": "3000", "BTC": "60000", "SOL": "150", "LINK": "15", "AVAX": "25"})
            if req["type"] == "candleSnapshot":
                q = req["req"]
                # 5 分足の bot (x2_multicoin) もいる
                step = {"5m": 300_000}.get(q["interval"], HOUR)
                rows = [
                    {"t": t, "o": "3000", "h": "3001", "l": "2999", "c": "3000", "v": "1"}
                    for t in range(q["startTime"] // step * step, cur, step)
                ]
                return 200, json.dumps(rows)
            if req["type"] == "fundingHistory":
                rows = [
                    {"coin": "ETH", "fundingRate": "0.00003", "premium": "0", "time": t}
                    for t in range(req["startTime"] // HOUR * HOUR + HOUR, req["endTime"] + 1, HOUR)
                ][:500]
                return 200, json.dumps(rows)
        if "/ticker" in url:  # Coinbase: /products/BTC-USD/ticker
            return 200, json.dumps({"price": "3000"})
        if "/candles" in url:  # Coinbase: /products/BTC-USD/candles?granularity=3600&start=&end=
            q = parse_qs(urlparse(url).query)
            g, start, end = (int(q[k][0]) for k in ("granularity", "start", "end"))
            # 新しい順・[時刻(秒), 安値, 高値, 始値, 終値, 出来高]。右肩上がりの系列にする
            times = list(range(end // g * g, start - 1, -g))
            return 200, json.dumps([[t, "1", "1", "1", str(3000 + (t - times[-1]) // g), "1"] for t in times])
        return 404, ""


def make_app(bots=None):
    db = SqliteDB()
    migrate(db)
    bots = bots_for_mode([replace(b, deploy=("paper",)) for b in bots or map(load_bot, bot_ids())], "paper")
    return App(bots, Settings(mode="paper", admin_token="t"), db, FakeExchanges(), build="abc"), db


async def test_every_paper_bot_runs_one_tick_without_errors():
    app, db = make_app()
    assert (await app.handle("GET", "http://s/healthz", {})).status == 503  # まだ tick が動いていない
    await app.scheduled(MINUTE_CRON, NOW)
    # 高頻度 bot (interval) は毎分 tick では動かない。サーバーのループが呼ぶ入口で 1 回動かす
    assert app.fast_bots
    await app.fast_scheduled(NOW, app.fast_bots)

    rows = await db.query("SELECT bot_id, status, portfolio, halt_reason FROM bot_state ORDER BY bot_id")
    assert [r["bot_id"] for r in rows] == PAPER_BOTS
    assert not await db.query("SELECT * FROM events WHERE level='error'")
    # 足が足りないと戦略が呼ばれないまま通ってしまうので、高頻度 bot に「足が足りない」が出ていないことも見る
    fast_ids = [b.id for b in app.fast_bots]
    assert not [e for e in await db.query("SELECT * FROM events WHERE level='warn'") if e["bot_id"] in fast_ids]
    assert all(r["halt_reason"] is None for r in rows)

    hb = (await db.query("SELECT * FROM heartbeat"))[0]
    assert hb["build"] == "abc" and hb["bots"] == len(PAPER_BOTS)

    res = await app.handle("GET", "http://s/api/bots", {"authorization": "Bearer t"})
    assert res.status == 200 and {b["id"] for b in json.loads(res.body)} == set(PAPER_BOTS)
    assert (await app.handle("GET", "http://s/", {})).status == 401


async def test_spot_and_perp_legs_are_opened_together_in_one_tick():
    app, db = make_app([sample_bots.domestic_carry])
    await app.scheduled(MINUTE_CRON, NOW)
    assert not await db.query("SELECT * FROM events WHERE level='error'")
    pos = json.loads((await db.query("SELECT portfolio FROM bot_state"))[0]["portfolio"])["positions"]
    assert pos["spot"][0] > 0 > pos["perp"][0]  # 偽データは現物と先物で値段が違うので向きだけ見る
