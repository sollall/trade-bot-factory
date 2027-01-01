import json
import re

import pytest

from tbf import Bot
from tbf.worker.app import App, Settings
from tbf.worker.ops import STALE_MS, open_positions, unknown_instruments, unmanaged_positions

from test_worker import NOW, FakeHttp, FakeMarket, carry_bot, make_db, single_bot


def make_app(bots, db, http=None, **settings):
    markets = {"binance": FakeMarket(3000), "hyperliquid": FakeMarket(3000)}
    return App(bots, Settings(mode="paper", admin_token="t", webhook_url="https://hook", **settings), db, http or FakeHttp(), markets, build="abc123")


async def test_heartbeat_and_healthz():
    db = make_db()
    app = make_app([carry_bot()], db)
    res = await app.handle("GET", "https://w/healthz", {}, now=NOW)
    assert res.status == 503 and json.loads(res.body)["ok"] is False

    await app.scheduled("* * * * *", NOW)
    res = await app.handle("GET", "https://w/healthz", {}, now=NOW + 1000)  # 認証なしで見られる
    body = json.loads(res.body)
    assert res.status == 200 and body["ok"] and body["build"] == body["last_tick_build"] == "abc123"
    assert body["mode"] == "paper" and body["bots"] == 1 and body["last_tick_errors"] == 0
    assert "equity" not in res.body  # 成績は出さない

    res = await app.handle("GET", "https://w/healthz", {}, now=NOW + STALE_MS + 1)
    assert res.status == 503 and "last tick" in json.loads(res.body)["reason"]


async def test_heartbeat_with_no_bots_and_ping():
    class PingHttp(FakeHttp):
        async def request(self, method, url, headers=None, body=None):
            self.posts.append((method, url))
            return 200, ""

    db, http = make_db(), PingHttp()
    app = make_app([], db, http, heartbeat_url="https://hc.example/ping/x")
    await app.scheduled("* * * * *", NOW)
    assert (await app.handle("GET", "https://w/healthz", {}, now=NOW)).status == 200
    assert http.posts == [("GET", "https://hc.example/ping/x")]


async def test_heartbeat_counts_bot_errors():
    db = make_db()
    bad = Bot(id="bad", symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, strategy=lambda ctx: 1 / 0)
    app = make_app([bad, carry_bot()], db)
    await app.scheduled("* * * * *", NOW)
    hb = json.loads((await app.handle("GET", "https://w/healthz", {}, now=NOW)).body)
    assert hb["ok"] and hb["last_tick_errors"] == 1


async def test_metrics():
    db = make_db()
    app = make_app([carry_bot(description='現物ロング + 先物ショート "carry"')], db)
    assert (await app.handle("GET", "https://w/metrics", {}, now=NOW)).status == 401
    before = await app.handle("GET", "https://w/metrics", {"Authorization": "Bearer t"}, now=NOW)
    assert 'tbf_bot_errors_1h{mode="paper",bot="carry"} 0' in before.body
    # Grafana の一覧に出す戦略の説明。初回の実行より前から出る
    assert 'tbf_bot_info{mode="paper",bot="carry",description="現物ロング + 先物ショート \\"carry\\""} 1' in before.body.splitlines()
    await app.scheduled("* * * * *", NOW)
    res = await app.handle("GET", "https://w/metrics", {"Authorization": "Bearer t"}, now=NOW + 5000)
    assert res.status == 200 and res.content_type.startswith("text/plain")
    lines = res.body.splitlines()
    assert 'tbf_build_info{mode="paper",build="abc123"} 1' in lines
    assert 'tbf_bot_running{mode="paper",bot="carry"} 1' in lines
    assert 'tbf_heartbeat_age_seconds{mode="paper"} 5' in lines
    assert any(l.startswith('tbf_bot_equity_usd{mode="paper",bot="carry"} ') for l in lines)
    assert any(l.startswith('tbf_bot_position_qty{mode="paper",bot="carry",instrument="ETH:perp@hyperliquid"} -') for l in lines)
    assert "# TYPE tbf_bot_drawdown_ratio gauge" in lines
    assert "tbf_unmanaged_position_qty" not in res.body
    # 約定の履歴 (Grafana の表用)。建てた 2 本 (現物の買い・先物の売り) が 1 行ずつ
    assert "tbf_fill_timestamp_seconds" not in before.body
    fills = [l for l in lines if l.startswith("tbf_fill_timestamp_seconds{")]
    assert len(fills) == 2 and all(l.endswith(f" {NOW / 1000:.10g}") and 'kind="open"' in l and 'bot="carry"' in l for l in fills)
    assert {(i, s) for l in fills for i in re.findall(r'instrument="([^"]+)"', l) for s in re.findall(r'side="([^"]+)"', l)} == {
        ("ETHUSDT:spot@binance", "buy"), ("ETH:perp@hyperliquid", "sell"),
    }
    assert all(float(v) > 0 for l in fills for k in ("qty", "price") for v in re.findall(rf'{k}="([^"]+)"', l))


def test_fill_metrics_keep_only_the_latest_per_bot():
    from tbf.worker.ops import FILL_LIST, render_metrics

    bot = carry_bot()
    rows = [  # 古い順 (store.fill_rows と同じ)
        {"id": i, "time": NOW + i * 1000, "side": "sell" if i % 2 else "buy", "qty": 0.5, "price": 100 + i, "fee": 0.01,
         "realized_pnl": 1.25 if i % 2 else 0, "instrument": "perp", "reduce": i % 2, "reason": "x" * 200}
        for i in range(FILL_LIST + 5)
    ]
    text = render_metrics("paper", "b", NOW, [bot], [], None, {}, fills={"carry": rows, "gone": rows})
    lines = [l for l in text.splitlines() if l.startswith("tbf_fill_timestamp_seconds{")]
    assert len(lines) == FILL_LIST and all('bot="carry"' in l for l in lines)  # デプロイから外した bot は出さない
    assert 'id="4"' not in text and 'id="5"' in text and f'id="{FILL_LIST + 4}"' in text
    last = lines[-1]
    assert 'side="buy"' in last and 'kind="open"' in last and 'pnl="0"' in last and f'price="{100 + FILL_LIST + 4}"' in last
    assert 'kind="close"' in lines[-2] and 'pnl="1.25"' in lines[-2] and 'reason="' + "x" * 80 + '"' in lines[-2]


async def test_unmanaged_positions_reported():
    db, http = make_db(), FakeHttp()
    await make_app([carry_bot()], db).scheduled("* * * * *", NOW)  # carry が建てる
    # carry を消した版をデプロイした
    app = make_app([single_bot()], db, http)
    res = await app.handle("GET", "https://w/metrics", {"Authorization": "Bearer t"}, now=NOW)
    assert 'tbf_unmanaged_position_qty{mode="paper",bot="carry",instrument="perp"}' in res.body
    await app.scheduled("5 0 * * *", NOW)
    assert any("carry" in p and "持ち高が残っています" in p for p in http.posts)


def test_open_positions_formats():
    assert open_positions({"portfolio": json.dumps({"cash": {}, "positions": {"a": [1.5, 10], "b": [0, 0]}})}) == {"a": 1.5}
    assert open_positions({"portfolio": None, "qty": 2.0}) == {"(primary)": 2.0}
    assert open_positions({"portfolio": None, "qty": 0}) == {}
    rows = [
        {"bot_id": "kept", "portfolio": json.dumps({"positions": {"a": [1, 1]}})},
        {"bot_id": "gone_flat", "portfolio": json.dumps({"positions": {}})},
        {"bot_id": "gone_open", "portfolio": json.dumps({"positions": {"a": [-1, 1]}})},
    ]
    assert unmanaged_positions(rows, ["kept"]) == {"gone_open": {"a": -1.0}}


def test_unknown_instruments():
    rows = [{"bot_id": "carry", "portfolio": json.dumps({"positions": {"spot": [1, 1], "old_perp": [-1, 1]}})}]
    assert unknown_instruments(rows, [carry_bot()]) == {"carry": {"old_perp": -1.0}}
    assert unknown_instruments(rows, [single_bot()]) == {}  # 管理外は unmanaged_positions 側で扱う


def _fill(i, side, qty, price, pnl=0.0, fee=0.1, alias="A"):
    return {"id": i, "time": i * 1000, "side": side, "qty": qty, "price": price, "fee": fee, "realized_pnl": pnl, "instrument": alias}


def test_round_trips():
    from tbf.worker.ops import round_trips

    # 2 回に分けて建て、2 回に分けて手仕舞う。間に別の銘柄が入っても混ざらない
    rows = [
        _fill(1, "buy", 1, 100), _fill(2, "buy", 1, 110), _fill(3, "sell", 5, 10, alias="B"),
        _fill(4, "sell", 1, 120, 14.9), _fill(5, "sell", 1, 130, 24.9), _fill(6, "buy", 0.1 + 0.2, 90),
    ]
    (t,), still = round_trips(rows)
    assert (t["instrument"], t["side"], t["opened"], t["closed"], t["entry"], t["exit"]) == ("A", "long", 1000, 5000, 105, 125)
    assert t["pnl"] == pytest.approx(40 - 0.4)  # 値幅 40 から、4 回分の手数料
    assert {a: (x["side"], x["opened"]) for a, x in still.items()} == {"A": ("long", 6000), "B": ("short", 3000)}
    # 小数の丸めが残っても 0 とみなす
    done, still = round_trips([_fill(1, "buy", 0.1, 1), _fill(2, "buy", 0.2, 1), _fill(3, "sell", 0.3, 2, 0.2)])
    assert len(done) == 1 and not still
    # ドテン: 1 つの約定で手仕舞いと建てを兼ねる
    (t,), still = round_trips([_fill(1, "buy", 1, 100), _fill(2, "sell", 3, 110, 9.9)])
    assert t["pnl"] == pytest.approx(9.8) and still["A"]["side"] == "short" and still["A"]["in_qty"] == 2
    # 途中から見たとき: 建てたところが見えない往復は出さない
    done, still = round_trips([_fill(8, "sell", 1, 50, 1), _fill(9, "buy", 2, 60)], {"A": 2})
    assert done == [] and still["A"]["opened"] == 9000
    done, still = round_trips([_fill(8, "buy", 1, 50), _fill(9, "sell", 1, 60, 1)], {"A": 2})
    assert done == [] and not still


def test_small_prices_are_written_without_an_exponent():
    from tbf.promtext import price_text

    assert [price_text(v) for v in (0.0000123456789, 0.25, 65432.1, 120.0)] == ["0.0000123457", "0.25", "65432.1", "120"]
