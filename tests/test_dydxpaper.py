"""合成イベント。外部公開 API に依存せず時間条件と損益を確認する。"""

import gzip
import json
from dataclasses import asdict

import pytest

from tbf.dydxpaper.__main__ import dump, main, replay, summary
from tbf.dydxpaper.engine import Config, Engine


def bbo(mid, k="ref", qty=1, **extra):
    return dict(type=k, bid=mid-1, ask=mid+1, bid_size=qty, ask_size=qty, **extra)


def trade(source=3100, price=49700, side="SELL", kind="LIQUIDATED", size=.02, uid="a"):
    return dict(type="trade", id=uid, source_ms=source, price=price, side=side, kind=kind, size=size)


def scenario(side=1):
    return [
        (1000, dict(type="oracle", price=50000, initial=True)),
        (1000, bbo(50000, "book")),
        (1000, bbo(50000)),
        (1500, bbo(50000)),
        (2000, bbo(50000)),
        (2500, bbo(50000, "book")),
        (2500, bbo(50000)),
        (2600, bbo(50000-side*100)),
        (2700, bbo(50000-side*70)),
        (3000, {"type": "tick"}),
    ]


def simulate(events, **params):
    log = []
    e = Engine(Config(**params), log.append)
    for ts, data in events:
        e.on(ts, data)
    return e, log


@pytest.mark.parametrize("side,kind", [(1, "LIQUIDATED"), (-1, "LIMIT")])
def test_both_directions_realistic_execution_and_fees(side, kind):
    px = 50000-side*70
    e, log = simulate(scenario(side))
    limit = e.signal.limit
    assert e.signal.resting
    assert limit == (49790 if side > 0 else 50211)
    e.on(3120, dict(type="oracle", price=50000-side*105, source_ms=3050))
    e.on(3200, trade(price=limit-side, side="SELL" if side == 1 else "BUY", kind=kind))
    assert log[-1]["oracle_seen"] and e.pos.qty == .003
    e.on(3400, bbo(px, source_ms=3399))
    e.on(3410, bbo(px, qty=.001))
    assert e.pos.hedge is None
    e.on(3420, bbo(px))
    assert e.pos.hedge == pytest.approx((px-side)*(1-side*.0001))
    assert not e.pos.exit_at  # 約定前の板で利確しない
    e.on(3450, bbo(px, "book"))
    assert e.pos.exit_at == 3750
    e.on(3750, bbo(px, "book"))
    assert e.pos is not None
    e.on(3760, bbo(px))
    assert e.pos is None and e.signal is None
    r = log[-1]
    assert r["event"] == "close" and r["kind"] == kind and r["reason"] == "take"
    assert r["exit"] == pytest.approx((px-side)*(1-side*.0001))
    assert r["hedge_exit"] == pytest.approx((px+side)*(1+side*.0001))
    assert r["fees"] == pytest.approx(.003 * (limit + 5*(r["hedge"]+r["exit"]+r["hedge_exit"])) / 10000)
    assert r["net"] == pytest.approx(.003*side*(r["exit"]-limit+r["hedge"]-r["hedge_exit"])-r["fees"])
    assert r["net"] > 0


@pytest.mark.parametrize("print_", [
    trade(source=2999), trade(source=3000), trade(source=3250),
    trade(price=49790), trade(side="BUY"), trade(kind="DELEVERAGED"),
])
def test_no_false_fill(print_):
    e, _ = simulate(scenario())
    e.on(3200, print_)
    assert not e.pos


def test_time_of_activation_and_delayed_receipt():
    e, _ = simulate(scenario()[:-1])
    e.on(3050, {"type": "tick"})
    e.on(3200, trade(source=3040))
    e.on(3201, trade(source=3100))  # 同じIDを再配信
    assert not e.pos
    e.on(5600, trade(source=5500, uid="b"))
    assert not e.pos
    e.on(5700, trade(source=5499, uid="c"))
    assert e.pos is not None


def test_old_signal_post_only_and_invalid_data():
    e, rows = simulate(scenario()[:-2])
    e.on(2640, dict(type="oracle", price=49890, source_ms=2599))
    assert rows[-1]["reason"] == "caught_up" and e.stats["late_oracle"] == 1
    e, rows = simulate(scenario()[:-1])
    e.on(3000, bbo(49770, "book"))
    assert rows[-1]["reason"] == "post_only"
    e, rows = simulate(scenario()[:-1])
    e.on(2800, dict(type="book_unavailable"))
    e.on(3000, dict(type="tick"))
    assert rows[-1]["reason"] == "stale"
    e, _ = simulate(scenario()[:-1], oracle_age_ms=1000)
    assert e.signal is None
    e, _ = simulate(scenario())
    e.on(5600, dict(type="oracle", price=49800, source_ms=5550))
    assert not e.stats["oracle_hit"]
    e.on(8500, dict(type="tick"))
    assert e.signal is None


def test_min_quantity_hedge_failure_exits_without_phantom_pnl():
    e, rows = simulate(scenario())
    e.on(3200, trade(size=.0001))
    e.on(3400, bbo(49980))
    assert not e.stats["hedge"] and e.stats["unhedgeable"]
    e.on(3700, bbo(49500, "book"))
    assert rows[-1]["reason"] == "unhedgeable"
    assert rows[-1]["hedge"] == rows[-1]["hedge_exit"] == 0
    assert rows[-1]["net"] < 0


@pytest.mark.parametrize("reason", ["time", "stop"])
def test_loss_or_timeout_exits_with_delay(reason):
    e, rows = simulate(scenario())
    e.on(3200, trade(kind="LIMIT"))
    e.on(3400, bbo(49980))
    e.on(3500, bbo(49500 if reason == "stop" else 49800, "book"))
    if reason == "time":
        assert e.pos.exit_at is None
        e.on(13200, dict(type="tick"))
    at = e.pos.exit_at
    e.on(at, bbo(49500, "book"))
    e.on(at, bbo(50000))
    assert rows[-1]["reason"] == reason
    assert rows[-1]["net"] < 0


@pytest.mark.parametrize("fail", ["disconnect", "hedge_timeout", "exit_timeout", "stopped"])
def test_unpriced_does_not_count_as_flat(fail):
    e, rows = simulate(scenario())
    e.on(3200, trade())
    if fail == "disconnect":
        e.on(3201, dict(type="reset", venue="dydx", reason="timeout"))
    elif fail == "hedge_timeout":
        e.on(6500, dict(type="tick"))
    elif fail == "exit_timeout":
        e.on(3400, bbo(49980))
        e.on(13200, dict(type="tick"))
        e.on(16501, dict(type="tick"))
    else:
        e.stop()
    assert e.halted and not e.stats["close"]
    assert next(r for r in rows if r["event"] == "unpriced")["failure"] == fail


def test_no_rebound_no_quote_and_no_clock_reversal():
    e, _ = simulate(scenario()[:-2])
    for ts in (3000, 3500, 4000, 4300):
        e.on(ts, bbo(49900, "book"))
        e.on(ts, bbo(49900))
    assert e.stats["shock"] == 1 and e.stats["quote"] == 0
    with pytest.raises(ValueError):
        e.on(4200, bbo(50000))


def test_delayed_update_replaces_old_price_and_restarts_warmup():
    e, _ = simulate(scenario()[:7])
    e.on(5200, dict(type="oracle", price=49800, source_ms=2000))
    e.on(5201, dict(type="oracle", price=51000, source_ms=1990))
    e.on(5202, bbo(49800, "book"))
    e.on(5203, bbo(49800))
    assert e.oracle == 49800 and e.warm == 5203
    assert e.stats["late_update"] == e.stats["old_oracle"] == 1
    assert e.signal is None


def test_reset_only_clears_disconnected_venue_before_fill():
    e, _ = simulate(scenario())
    e.on(3010, dict(type="reset", venue="binance", reason="disconnect"))
    assert e.signal is None and e.oracle and e.ref is None
    e.on(3020, trade(source=3015))
    assert e.pos is None and e.stats["liquidation"] == 1
    e.on(3030, dict(type="reset", venue="dydx", reason="disconnect"))
    assert e.book is None and not e.oracle


def test_replay_repeatable_and_separate(tmp_path, capsys):
    tape = tmp_path / "events.jsonl.gz"
    data = scenario() + [(3200, trade()), (3400, bbo(49990)), (3450, bbo(49990, "book")),
                         (3800, bbo(49990, "book")), (3810, bbo(49990))]
    with gzip.open(tape, "xt") as f:
        dump(f, dict(format="dydxpaper-1", config=asdict(Config(size_btc=.002))))
        for ts, event in data:
            dump(f, dict(ts=ts, **event))
    result = replay(tape)
    assert result == replay(tape)
    assert result[-2]["event"] == "close"
    assert replay(tape, {"maker_bp": 2})[-2]["qty"] == .002
    assert "清算 1件" in summary(result)
    log = tmp_path / "log"
    log.write_text("".join(json.dumps(row)+"\n" for row in result))
    assert main(["report", "--log", str(log)]) == 0
    assert main(["replay", str(tape)]) == 0
    assert capsys.readouterr().out == (summary(result)+"\n")*2
    with pytest.raises(SystemExit):
        main(["run", "--record", str(tape)])
    with pytest.raises(SystemExit):
        main(["run", "--live"])


@pytest.mark.parametrize("args", [dict(size_btc=0), dict(slip_bp=-1), dict(gap_bp=float("nan")),
                                  dict(hedge_delay_ms=0), dict(gap_bp=2)])
def test_bad_parameters(args):
    with pytest.raises(ValueError):
        Config(**args)
