import json

import pytest

from tbf.monpump import __main__ as app
from tbf.monpump.strategy import (
    HOUR,
    MIN,
    WINDOW,
    additions,
    enter,
    equity,
    first_pump,
    initial,
    update,
)


def candles():
    return [
        [i * HOUR, 100, 120, 98, 115, 0, 0, 1000 if i >= 0 else 100]
        for i in range(-168, 3)
    ]


def test_spot():
    bars = candles()
    assert first_pump(bars, 0, HOUR - 1) is None
    assert first_pump(bars, 0, HOUR) == HOUR
    assert first_pump(bars, 1, 3 * HOUR) == 2 * HOUR
    bars[-3][7] = 999
    assert first_pump(bars, 0, HOUR) is None
    bars[-3][7] = 1000
    bars[-3][4] = 114.99
    assert first_pump(bars, 0, HOUR) is None
    assert first_pump([], 0, 0) is None


def opened():
    b = initial(1000)
    enter(b, "A", 0, HOUR, HOUR, 100)
    return b


def test_risk_and_restart(tmp_path):
    b = opened()
    assert b["positions"]["A"]["qty"] == 2
    assert b["positions"]["A"]["margin"] == 100
    assert equity(b) == pytest.approx(999.3)
    update(b, "A", HOUR + MIN, 150, [[HOUR, 100, 160, 90, 150]], [])
    app.save(tmp_path / "book", b)
    b = json.loads((tmp_path / "book").read_text())
    assert b["positions"]["A"]["stop"] == pytest.approx(112)
    update(b, "A", HOUR + 2 * MIN, 109, [[HOUR + MIN, 150, 150, 109, 109]], [])
    assert b["history"][-1]["price"] == pytest.approx(112 * 0.98)
    assert equity(b) == pytest.approx(1000 + b["history"][-1]["pnl"])
    enter(b, "A", 0, HOUR, HOUR, 100)
    assert not b["positions"]


def test_no_late_entry():
    for sig, now in [(HOUR, HOUR + MIN), (WINDOW + HOUR, WINDOW + HOUR)]:
        b = initial(1000)
        enter(b, "A", 0, sig, now, 100)
        assert not b["positions"]


def test_funding_and_delist():
    b = opened()
    rates = [{"fundingTime": HOUR + MIN, "fundingRate": "-0.01", "markPrice": "100"}]
    update(b, "A", HOUR + MIN, 100, [[HOUR, 100, 101, 98, 100]], rates)
    update(b, "A", HOUR + MIN, 100, [], rates, HOUR + MIN)
    assert b["history"][-1]["action"] == "delist"
    assert b["balance"] == pytest.approx(1000.6)


def test_gap_stop():
    b = opened()
    update(b, "A", HOUR + MIN, 80, [[HOUR, 75, 99, 70, 80]], [])
    assert b["history"][-1]["price"] == pytest.approx(75 * 0.98)


def test_tags():
    assert additions(
        "Binance Will Extend the Monitoring Tag to Include BANK, INIT & THE, Remove the Seed Tag for MORPHO on 2026-11-20"
    ) == (["BANK", "INIT", "THE"], [])
    assert additions("Binance Will Remove the Monitoring Tag for ONE") == ([], [])
    # Real 2025 title without "Include".
    assert additions("Binance Will Extend the Monitoring Tag to GPS on 2025-03-07") == (
        ["GPS"],
        [],
    )
    # An odd token is reported, the rest is kept.
    assert additions("Binance Will Extend the Monitoring Tag to Include AAA, b-c") == (
        ["AAA"],
        ["b-c"],
    )


def test_late_delist_fills_at_live_quote():
    b = opened()
    # Delist announced at HOUR + MIN but noticed only at HOUR + 6 * MIN.
    bars = [[HOUR + i * MIN, 90, 91, 89, 90] for i in range(6)]
    update(b, "A", HOUR + 6 * MIN, 80, bars, [], HOUR + MIN)
    last = b["history"][-1]
    assert last["action"] == "delist"
    assert last["price"] == 80 and last["time"] == HOUR + 6 * MIN


def test_funding_without_mark_price():
    b = opened()
    rates = [{"fundingTime": HOUR + MIN, "fundingRate": "-0.01", "markPrice": ""}]
    update(b, "A", HOUR + MIN, 100, [[HOUR, 100, 101, 98, 100]], rates)
    assert b["positions"]["A"]["funding"] == pytest.approx(2)


def test_last_candle_of_window(monkeypatch, tmp_path):
    tag = 12_000  # announcements land a few seconds after the hour
    runner = app.Runner(tmp_path / "state", initial(1000))
    end = WINDOW + tag
    signal = end // HOUR * HOUR
    bars = [
        [
            signal - i * HOUR,
            100,
            120,
            98,
            115 if i == 1 else 100,
            0,
            0,
            1000 if i == 1 else 100,
        ]
        for i in range(800, 0, -1)
    ]
    monkeypatch.setattr(
        app,
        "api",
        lambda url, **a: (
            bars
            if url == app.SPOT
            else {
                "symbols": [
                    {
                        "symbol": "AUSDT",
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                    }
                ]
            }
        ),
    )
    now = end + 5_000  # scanned 5 s after the window closed
    monkeypatch.setattr(app, "now_ms", lambda: now)
    monkeypatch.setattr(app, "ticker", lambda _: 100)
    runner.scan("AUSDT", tag, now)
    assert "AUSDT" in runner.book["positions"]


def test_scan(monkeypatch, tmp_path):
    runner = app.Runner(tmp_path / "state", initial(1000))

    def api(url, **args):
        if url == app.SPOT:
            return candles()
        return {
            "symbols": [
                {"symbol": "AUSDT", "status": "TRADING", "contractType": "PERPETUAL"}
            ]
        }

    monkeypatch.setattr(app, "api", api)
    monkeypatch.setattr(app, "now_ms", lambda: HOUR + 500)
    monkeypatch.setattr(app, "ticker", lambda _: 100)
    runner.scan("AUSDT", 0, HOUR)
    assert json.loads(runner.path.read_text())["positions"]["AUSDT"]["qty"] == 2


def test_drawdown():
    b = opened()
    b["positions"]["A"]["mark"] = 150
    top = app.metrics(b)["equity"]
    b["positions"]["A"]["mark"] = 100
    worst = app.metrics(b)["max_drawdown"]
    assert worst == pytest.approx(-100 / top)
    b["positions"]["A"]["mark"] = 200
    assert app.metrics(b)["max_drawdown"] == worst


def test_delist_sources(monkeypatch):
    from tbf.delistwatch.announce import Article

    monkeypatch.setattr(
        app,
        "articles",
        lambda *_: [
            Article("a", "Binance Will Delist AAA, BBB on 2026-12-31", 100),
            Article(
                "b",
                "Binance Futures Will Delist Multiple USDⓈ-M Perpetual Contracts",
                200,
            ),
            Article(
                "c", "Binance Margin And Loans Will Delist DDD, EEE on 2026-12-18", 300
            ),
        ],
    )
    monkeypatch.setattr(app, "futures_symbols", lambda _: {"CCCUSDT"})
    close, block = app.delists(0)
    assert close == {"AAAUSDT": 100, "BBBUSDT": 100, "CCCUSDT": 200}
    # Margin delistings stop new entries (as in the backtest) but do not close.
    assert block == {**close, "DDDUSDT": 300, "EEEUSDT": 300}


def test_paper_cycle(monkeypatch, tmp_path):
    path = tmp_path / "paper.json"
    monkeypatch.setattr(app, "now_ms", lambda: HOUR + 500)
    monkeypatch.setattr(
        app, "delists", lambda since: ({"REMOVED": HOUR}, {"REMOVED": HOUR})
    )
    monkeypatch.setattr(
        app, "watch", lambda now, errors=None: {"AAA": 0, "REMOVED": 0, "USED": 0}
    )
    monkeypatch.setattr(app, "api", lambda *a, **kw: [])
    book = initial(1000)
    book["used"]["USED"] = 0
    runner = app.Runner(path, book)
    runner.tick()
    status = app.summary(json.loads(path.read_text()))
    assert status["waiting"] == ["AAA"]
    assert status["errors"] == ["scan:AAA"]
    assert not status["stale"]
    monkeypatch.setattr(app, "now_ms", lambda: HOUR + 4 * MIN)
    assert app.summary(book)["stale"]


def test_status_offline(tmp_path, monkeypatch, capsys):
    path = tmp_path / "paper.json"
    app.save(path, opened())
    before = path.read_bytes()
    monkeypatch.setattr("sys.argv", ["monpump", "--status", "--state", str(path)])
    monkeypatch.setattr(app, "read", lambda *a, **k: pytest.fail("network"))
    app.main()
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "paper" and report["positions"]["A"]["margin"] == 100
    assert path.read_bytes() == before


def test_paper_metrics(tmp_path, monkeypatch):
    path = tmp_path / "paper.json"
    monkeypatch.setattr(app, "now_ms", lambda: 2 * HOUR)
    labels = '{mode="paper",bot="monpump"}'
    assert f"tbf_bot_errors_1h{labels} 0" in app.render_metrics(path, [])
    book = opened()
    book["poll"] = {"time": 2 * HOUR}
    app.save(path, book)
    text = app.render_metrics(path, [(HOUR, 5), (2 * HOUR, 2)])
    assert f"tbf_bot_errors_1h{labels} 2" in text
    assert f"tbf_bot_running{labels} 1" in text
    assert f"tbf_bot_equity_usd{labels} {equity(book)}" in text
    assert 'instrument="A"' in text
    monkeypatch.setattr(app, "now_ms", lambda: 2 * HOUR + 181_000)
    assert f"tbf_bot_running{labels} 0" in app.render_metrics(path, [])


def test_detail_metrics(tmp_path, monkeypatch):
    path = tmp_path / "paper.json"
    monkeypatch.setattr(app, "now_ms", lambda: 2 * HOUR)
    book = opened()
    book["poll"] = {"time": 2 * HOUR - MIN, "waiting": ["B", "OLD"], "tags": {"B": 0}, "errors": ["scan:B"]}
    book["history"].append({"action": "stop", "symbol": "Z", "pnl": -5})
    app.save(path, book)
    rows = dict(
        line.rsplit(" ", 1) for line in app.render_metrics(path, []).splitlines() if line[0] != "#"
    )
    assert float(rows["monpump_poll_age_seconds"]) == 60
    assert float(rows["monpump_waiting"]) == 2 and 'monpump_watch{symbol="OLD"}' in rows
    assert float(rows['monpump_watch_until_seconds{symbol="B"}']) == WINDOW / 1000
    assert 'monpump_watch_until_seconds{symbol="OLD"}' not in rows
    assert rows['monpump_error{kind="scan:B"}'] == "1"
    assert float(rows['monpump_position_stop_price{symbol="A"}']) == 85
    assert float(rows['monpump_position_margin_usd{symbol="A"}']) == 100
    assert float(rows["monpump_pnl_usd"]) == pytest.approx(equity(book) - 1000)
    assert float(rows["monpump_realized_pnl_usd"]) == -5


def test_tick_saves_tag_times(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "now_ms", lambda: HOUR + 500)
    monkeypatch.setattr(app, "delists", lambda since: ({}, {}))
    monkeypatch.setattr(app, "watch", lambda now, errors=None: {"AAA": 7})
    monkeypatch.setattr(app, "api", lambda *a, **kw: [])
    path = tmp_path / "paper.json"
    app.Runner(path, initial(1000)).tick()
    assert json.loads(path.read_text())["poll"]["tags"] == {"AAA": 7}
