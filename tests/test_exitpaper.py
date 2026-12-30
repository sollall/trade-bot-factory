"""Replay the fixed sizes without any RPC access."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tbf.exitpaper import __main__ as runner
from tbf.exitpaper import alusd, rotation
from tbf.redeempaper.engine import UNIT


def buying(h, **extras):
    row = dict(height=h, final=h-100, paused=False, price=UNIT, fee=10**9,
               sell=8*UNIT, tokens=8*UNIT, minimum=1, payout=9*UNIT, requested=2*UNIT)
    return {**row, **extras}


@pytest.mark.parametrize("h,first,claim,start,end,buy_fee,sell_fee,restore,expected", [
    (21895543, 8572607646696681478, 8538380986881593254, 1194575384726815366,
     1194673957086336436, 2141379549, 738500359, 8542292956425065801, 0.49860),
    (26508882, 8340278102099253840, 8289381374598054046, 1250280139982198450,
     1250364642050375529, 107489478, 43322699, 8290651689380543209, 0.24891),
])
def test_rotation_replay(h, first, claim, start, end, buy_fee, sell_fee, restore, expected):
    s = {}
    assert rotation.advance(s, buying(h, payout=first)) == "SIGNAL"
    assert rotation.advance(s, buying(h+2)) == "PENDING"
    assert rotation.advance(s, buying(h+4, payout=claim, price=start, fee=buy_fee+10**9)) == "OPEN"
    row = dict(height=h+7204, price=end, fee=sell_fee+10**9, funded=2*UNIT+claim,
               paused=False, final=h+3604, lag=3600, restore=restore)
    for key, value in [("height", h+7203), ("funded", row["funded"]-1), ("paused", True),
                       ("final", h+3603), ("restore", 0)]:
        assert rotation.advance(s, {**row, key: value}) == "WAIT"
    assert rotation.advance(s, row) == "CLOSE"
    assert row["pnl_wei"] / UNIT == pytest.approx(expected, abs=0.000005)
    assert rotation.advance(s, buying(h+7205)) == "REARM"
    assert rotation.advance(s, buying(h+7206, payout=8*UNIT)) == "SKIP"
    assert rotation.advance(s, buying(h+7207)) == "SIGNAL"


def test_missing_confirmation_and_cancel():
    state = {}
    assert rotation.advance(state, buying(1000)) == "SIGNAL"
    assert rotation.advance(state, buying(1005)) == "SIGNAL"
    assert rotation.advance(state, buying(1009, paused=True)) == "CANCEL"
    assert rotation.advance(state, buying(1013)) == "SIGNAL"
    assert rotation.advance(state, buying(1017, payout=8*UNIT)) == "CANCEL"
    assert not state


def test_alusd_26708274():
    assert alusd.TOTAL == 8380632909523274885149
    slot = [78791896114205027600772, 2**256 - 276435]
    amount = 2659079166100102674684
    liq = 246879235642341069548
    b = alusd.dola_out(amount, slot, liq, 100)
    assert b == 2629584435
    with pytest.raises(ValueError, match="boundary"):
        alusd.dola_out(amount, slot, 10**15, 100)
    quote = alusd.compare(1798212623, 416899227, [438319331, b, 4382708618, 657373833],
                          [4029340294, 4034000907])
    assert (quote["four"], quote["two"], quote["advantage"]) == (8107986217, 8063341201, 44089050)
    assert quote["pass4"] and quote["pass2"]
    assert "pnl_wei" not in quote
    expensive = alusd.compare(1798212623, 50*10**9, quote["legs"], quote["halves"])
    assert expensive["advantage"] < 0 and not expensive["pass4"]
    with pytest.raises(ValueError):
        alusd.compare(1798212623, 416899227, [1, 2, 3, 0], [1, 2])


def test_daily_recheck_and_duplicate(monkeypatch):
    target = 1798212600
    blocks = {h: SimpleNamespace(height=h, ts=target+11+(h-100)*12, hash=str(h),
                                 read=lambda *args: {"parentHash": "100"}) for h in range(99, 105)}
    monkeypatch.setattr(runner, "Block", lambda net, height=102: blocks[height])
    monkeypatch.setattr(runner, "verify", lambda block: None)
    monkeypatch.setattr(alusd, "quote", lambda b: dict(pass4=True, pass2=b.height == 101))
    db = sqlite3.connect(":memory:")
    runner.initialize(db)
    for _ in range(3):
        runner.scan(db, "alusd")
    assert db.execute("SELECT height,event FROM samples ORDER BY height").fetchall() == [
        (100, "DAILY"), (101, "RECHECK")]
    row = json.loads(db.execute("SELECT body FROM samples WHERE height=101").fetchone()[0])
    assert row["confirmed4"] and not row["confirmed2"]
    db.close()


def test_rotation_restart(tmp_path, monkeypatch):
    path = tmp_path / "rotation.sqlite"
    block = SimpleNamespace(height=1000, ts=2000, hash="a", read=lambda *args: {"hash": "a"})
    monkeypatch.setattr(runner, "Block", lambda net: block)
    monkeypatch.setattr(runner, "verify", lambda b: None)
    monkeypatch.setattr(rotation, "quote", lambda b, state: buying(b.height))
    for i in (0, 4, 4):
        db = sqlite3.connect(path)
        runner.initialize(db)
        block.height, block.ts = 1000+i, 2000+12*i
        runner.scan(db, "rotation")
        if i:
            assert runner.latest(db)[2]["position"]["height"] == 1004
            assert db.execute("SELECT count(*) FROM samples").fetchone()[0] == 2
        db.close()
    body = runner.metrics.render(path, "rotation")
    assert 'exitpaper_open{model="rotation"} 1' in body
    assert 'exitpaper_closed{model="rotation"} 0' in body
    assert 'exitpaper_signals{model="rotation"} 1' in body
    assert 'exitpaper_last_event{model="rotation",event="OPEN"} 1' in body


def test_alusd_failure_before_first_quote(tmp_path):
    path = tmp_path / "alusd.sqlite"
    db = sqlite3.connect(path)
    runner.initialize(db)
    assert "exitpaper_last_failure_reason" not in runner.metrics.render(path, "alusd")
    db.execute("INSERT INTO failures VALUES (100, 'ValueError: insufficient observed backing')")
    db.commit()
    body = runner.metrics.render(path, "alusd")
    assert 'exitpaper_last_success_seconds{model="alusd"} 0' in body
    assert 'exitpaper_last_failure_reason{model="alusd",reason="BACKING"} 1' in body
    db.execute("INSERT INTO failures VALUES (200, 'ValueError: private detail')")
    db.commit()
    db.close()
    body = runner.metrics.render(path, "alusd")
    assert 'exitpaper_last_failure_seconds{model="alusd"} 200' in body
    assert 'exitpaper_last_failure_reason{model="alusd",reason="OTHER"} 1' in body
    assert "private detail" not in body and "BACKING" not in body


def test_alusd_metrics_keep_last_daily_result_between_quotes(tmp_path):
    path = tmp_path / "alusd.sqlite"
    db = sqlite3.connect(path)
    runner.initialize(db)
    assert "exitpaper_last_event" not in runner.metrics.render(path, "alusd")
    quote = {"four": 10_000_000, "two": 9_000_000, "advantage": 990_000}
    db.executemany("INSERT INTO samples VALUES (?, ?, 'hash', ?, ?, '{}')", [
        (1, 100, "RECHECK", json.dumps(dict(quote, confirmed4=False, confirmed2=True))),
        (2, 200, "RECHECK", json.dumps(dict(quote, confirmed4=True, confirmed2=False))),
        (3, 300, "QUOTE", json.dumps(quote)),
    ])
    db.commit()
    db.close()
    body = runner.metrics.render(path, "alusd")
    assert 'exitpaper_last_event{model="alusd",event="QUOTE"} 1' in body
    assert 'exitpaper_last_recheck_seconds{model="alusd"} 200' in body
    assert 'exitpaper_confirmed{model="alusd",legs="4"} 1' in body
    assert 'exitpaper_confirmed{model="alusd",legs="2"} 0' in body
    assert "exitpaper_signals" not in body


def test_daily_reorg_does_not_pass(tmp_path, monkeypatch):
    path = tmp_path / "alusd.sqlite"
    db = sqlite3.connect(path)
    runner.initialize(db)
    ts = 1798212611
    state = {"daily": {"height": 100, "hash": "old", "pass4": True, "pass2": True}}
    quote = {"four": 10_000_000, "two": 9_000_000, "advantage": 990_000}
    db.execute("INSERT INTO samples VALUES (100, ?, 'old', 'DAILY', ?, ?)",
               (ts, json.dumps(quote), json.dumps(state)))
    db.commit()
    block = SimpleNamespace(height=101, ts=ts+12, read=lambda *args: {"parentHash": "other"})
    monkeypatch.setattr(runner, "Block", lambda *args: block)
    monkeypatch.setattr(alusd, "quote", lambda b: {"pass4": True, "pass2": True})
    with pytest.raises(ValueError, match="orphaned"):
        runner.scan(db, "alusd")
    assert runner.latest(db) == (100, ts, state)
    db.close()
    body = runner.metrics.render(path, "alusd")
    assert 'exitpaper_advantage_usdc{model="alusd"} 0.99' in body
    assert 'exitpaper_last_recheck_seconds{model="alusd"} 0' in body
    assert "exitpaper_confirmed" not in body
    assert "excess_steth" not in body
