"""
worker/entry.py (Cloudflare 固有の層) を、js / pyodide / workers モジュールのスタブで動かす。
本物の Pyodide ランタイムではないが、D1 / fetch / Response の受け渡しと
scripts/build_worker.py の成果物がそのまま import できることを確認する。
"""

import importlib
import json
import subprocess
import sys
import types
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tbf.registry import bot_ids, load_bot
from tbf.worker.db import SqliteDB

ROOT = Path(__file__).resolve().parent.parent
# paper Worker が動かす bot は bots/ から導出する (直書きすると bot を増やすたびに落ちる)
PAPER_BOTS = sorted(i for i in bot_ids() if "paper" in load_bot(i).deploy)
HOUR = 3_600_000
NOW = 1_800_000_000_000 // HOUR * HOUR + 30_000


class FakeStmt:
    def __init__(self, db, sql, args=()):
        self.db, self.sql, self.args = db, sql, args

    def bind(self, *args):
        assert all(a is not None for a in args), "None must not reach D1.bind"
        return FakeStmt(self.db, self.sql, args)

    async def run(self):
        n = await self.db.execute(self.sql, self.args)
        return types.SimpleNamespace(meta=types.SimpleNamespace(changes=n))

    async def all(self):
        return types.SimpleNamespace(results=await self.db.query(self.sql, self.args))


class FakeD1:
    def __init__(self, db):
        self.db = db

    def prepare(self, sql):
        return FakeStmt(self.db, sql)


class FakeFetchResponse:
    def __init__(self, status, text):
        self.status, self._text = status, text

    async def text(self):
        return self._text


async def fake_fetch(url, opts):
    # Coinbase の candles は User-Agent が無いと 400 を返す。本物と同じように断ることで、
    # 「手元では通るのに Worker だけ毎 tick 落ちる」型の不具合をここで捕まえる (TRA-81)
    if not {k.lower(): v for k, v in (opts.get("headers") or {}).items()}.get("user-agent"):
        return FakeFetchResponse(400, json.dumps({"message": "User-Agent header is required."}))
    if "hyperliquid" in url:
        req = json.loads(opts["body"])
        cur = NOW // HOUR * HOUR
        if req["type"] == "allMids":
            mids = {"ETH": "3000", "BTC": "60000", "SOL": "150", "LINK": "15", "AVAX": "25"}
            return FakeFetchResponse(200, json.dumps(mids))
        if req["type"] == "candleSnapshot":
            q = req["req"]
            step = {"5m": 300_000}.get(q["interval"], HOUR)  # 5 分足の bot (x2_multicoin) もいる
            rows = [
                {"t": t, "o": "3000", "h": "3001", "l": "2999", "c": "3000", "v": "1"}
                for t in range(q["startTime"] // step * step, cur, step)
            ]
            return FakeFetchResponse(200, json.dumps(rows))
        if req["type"] == "fundingHistory":
            rows = [
                {"coin": "ETH", "fundingRate": "0.00003", "premium": "0", "time": t}
                for t in range(req["startTime"] // HOUR * HOUR + HOUR, req["endTime"] + 1, HOUR)
            ][:500]
            return FakeFetchResponse(200, json.dumps(rows))
    if "/ticker" in url:  # Coinbase: /products/BTC-USD/ticker
        return FakeFetchResponse(200, json.dumps({"price": "3000"}))
    if "/candles" in url:  # Coinbase: /products/BTC-USD/candles?granularity=3600&start=&end=
        q = parse_qs(urlparse(url).query)
        g, start, end = (int(q[k][0]) for k in ("granularity", "start", "end"))
        # 新しい順・[時刻(秒), 安値, 高値, 始値, 終値, 出来高]。右肩上がりの系列にする
        times = list(range(end // g * g, start - 1, -g))
        rows = [[t, "1", "1", "1", str(3000 + (t - times[-1]) // g), "1"] for t in times]
        return FakeFetchResponse(200, json.dumps(rows))
    return FakeFetchResponse(404, "")


class FakeResponse:
    def __init__(self, body, status=200, headers=None):
        self.body, self.status, self.headers = body, status, headers


@pytest.fixture
def entry(monkeypatch):
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_worker.py")], check=True, capture_output=True)
    js = types.ModuleType("js")
    js.JSON = types.SimpleNamespace(stringify=json.dumps)
    js.Object = types.SimpleNamespace(fromEntries=dict)
    js.fetch = fake_fetch
    ffi = types.ModuleType("pyodide.ffi")
    ffi.to_js = lambda v, dict_converter=None: v
    pyodide = types.ModuleType("pyodide")
    pyodide.ffi = ffi
    workers = types.ModuleType("workers")
    workers.Response = FakeResponse
    workers.WorkerEntrypoint = type("WorkerEntrypoint", (), {})
    for name, mod in {"js": js, "pyodide": pyodide, "pyodide.ffi": ffi, "workers": workers}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    # .build/ を Cloudflare と同じくモジュールルートにする
    monkeypatch.syspath_prepend(str(ROOT / ".build"))
    for m in [m for m in sys.modules if m in ("entry", "bot_registry", "build_info") or m == "bots" or m.startswith("bots.")]:
        monkeypatch.delitem(sys.modules, m)
    return importlib.import_module("entry")


def make_worker(entry, db, **env):
    w = entry.Default()
    w.env = types.SimpleNamespace(DB=FakeD1(db), MODE="paper", **env)
    return w


def migrated_db():
    db = SqliteDB()
    for f in sorted((ROOT / "migrations").glob("*.sql")):
        db.migrate(f.read_text())
    return db


async def test_scheduled_and_fetch_through_entry(entry):
    db = migrated_db()
    w = make_worker(entry, db, ADMIN_TOKEN="t")
    await w.scheduled(types.SimpleNamespace(cron="* * * * *", scheduledTime=float(NOW)))

    rows = await db.query("SELECT bot_id, status, portfolio, halt_reason FROM bot_state ORDER BY bot_id")
    assert [r["bot_id"] for r in rows] == PAPER_BOTS
    assert not await db.query("SELECT * FROM events WHERE level='error'")
    pf = {r["bot_id"]: json.loads(r["portfolio"]) for r in rows}
    # 上昇トレンドのデータなので sma_cross は買っている
    assert pf["sma_cross"]["positions"]["BTCUSDT"][0] > 0
    # ファンディング年率 26% なので両方ともヘッジ建て
    for b in ("eth_funding_carry", "eth_funding_hedged"):
        assert pf[b]["positions"]["spot"][0] == -pf[b]["positions"]["perp"][0]
    # halt_reason は NULL のまま (None を D1 に渡さず NULL リテラルに置換している)
    assert all(r["halt_reason"] is None for r in rows)

    req = types.SimpleNamespace(method="GET", url="https://w/api/bots", headers={"authorization": "Bearer t"})
    res = await w.fetch(req)
    assert res.status == 200 and res.headers["content-type"] == "application/json"
    assert {b["id"] for b in json.loads(res.body)} == set(PAPER_BOTS)

    req = types.SimpleNamespace(method="GET", url="https://w/", headers={})
    assert (await w.fetch(req)).status == 401


async def test_js_http_always_sends_user_agent(entry, monkeypatch):
    """fetch は User-Agent を付けないので JsHttp が付ける。手元の urllib と同じ値にする"""
    import js

    from tbf.http import USER_AGENT

    seen = {}

    async def spy(url, opts):
        seen.update(opts)
        return FakeFetchResponse(200, "{}")

    monkeypatch.setattr(js, "fetch", spy)
    monkeypatch.setattr(entry, "js_fetch", spy)

    await entry.JsHttp().request("GET", "https://api.exchange.coinbase.com/products/BTC-USD/candles")
    assert seen["headers"]["user-agent"] == USER_AGENT

    # 呼び出し側が渡すヘッダは消えない (Hyperliquid の content-type)
    await entry.JsHttp().request("POST", "https://x/info", {"content-type": "application/json"}, "{}")
    assert seen["headers"] == {"user-agent": USER_AGENT, "content-type": "application/json"}


def test_d1_null_substitution(entry):
    d1 = entry.D1(FakeD1(None))
    stmt = d1._stmt("UPDATE t SET a=?, b=? WHERE c=?", [1, None, 3])
    assert stmt.sql == "UPDATE t SET a=?, b=NULL WHERE c=?" and stmt.args == (1, 3)


async def test_healthz_reports_build_after_tick(entry):
    import build_info

    db = migrated_db()
    w = make_worker(entry, db, ADMIN_TOKEN="t")
    req = types.SimpleNamespace(method="GET", url="https://w/healthz", headers={})
    assert (await w.fetch(req)).status == 503  # まだ cron が動いていない
    await w.scheduled(types.SimpleNamespace(cron="* * * * *", scheduledTime=float(NOW)))
    hb = (await db.query("SELECT * FROM heartbeat"))[0]
    assert hb["build"] == build_info.BUILD and hb["bots"] == len(PAPER_BOTS)
