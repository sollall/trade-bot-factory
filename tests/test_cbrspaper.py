from contextlib import closing
from dataclasses import replace

import pytest

from tbf.cbrspaper import market
from tbf.cbrspaper.book import Book, CAPITAL, FEE
from tbf.cbrspaper.market import COIN, HOUR, WINDOW, Snapshot

T = 500 * HOUR
HISTORY = {T - i*HOUR: (.00002, .002, .00001) for i in range(WINDOW)}


def snap(ts=T+120):
    return Snapshot(ts, 100, [(100, 20)], [(100.01, 20)], [(99.99, 20)], [(100, 20)])


def test_rates_are_hourly_signed_and_matched():
    lt = {"fundings": [dict(timestamp=T, direction="short", value="0.003", rate="0.0024"),
                       dict(timestamp=T+HOUR, direction="long", value="0.001", rate="0.0008")]}
    hl = [dict(time=T*1000+4, coin=COIN, fundingRate="-0.00001")]
    assert market.rates(lt, hl)[T] == pytest.approx((-.000024, -.003, -.00001))
    assert len(market.rates(lt, hl)) == 1
    with pytest.raises(ValueError):
        market.rates(lt, hl * 2)
    hl[0]["fundingRate"] = "nan"
    with pytest.raises(ValueError):
        market.rates(lt, hl)


def test_public_books_and_freshness():
    details = {"order_book_details": [dict(symbol="CBRS", market_id=175, market_type="perp", status="active",
                                            multiplier=1, supported_size_decimals=4, min_base_amount=.03, min_quote_amount=10)]}
    meta = [{"universe": [dict(name=COIN, szDecimals=2)]}, [dict(oraclePx="100")]]
    lt = dict(bids=[dict(price=p, remaining_base_amount=2) for p in (99,100)],
              asks=[dict(price=101, remaining_base_amount=8)])
    hl = dict(coin=COIN, time=T*1000, levels=[[dict(px=98, sz=9)], [dict(px=99, sz=8)]])
    s = market.parse(T, details, meta, lt, hl)
    assert s.prices(4) == (99.5, 101, 98, 99)
    assert s.prices(4.01) is None
    with pytest.raises(ValueError):
        market.parse(T+6, details, meta, lt, hl)
    hl["levels"][0][0]["px"] = 99
    with pytest.raises(ValueError):
        market.parse(T, details, meta, lt, hl)


def test_restart_settlement_and_full_round_trip(tmp_path):
    p = tmp_path / "funding.db"
    end = T + HOUR
    with closing(Book(p)) as b:
        s = snap(end-120)
        assert b.record(s.ts, HISTORY, s) == "OPEN"
        q = b.account().qty
        assert q == 4.74
        assert b.db.execute("SELECT count(*) FROM payments").fetchone()[0] == 0
    with closing(Book(p)) as b:
        assert b.record(end, {}, snap(end)) == "REVIEW"
        assert "tbf_bot_equity_usd" not in b.metrics(end)
        assert b.record(end+60, {end: (.0001,.01,.00001)}, snap(end+60)) == "HOLD"
        assert b.record(end+60, {}, snap(end+60)) == "IGNORE"
        assert b.record(end+120, {}, snap(end+120)) == "HOLD"
        assert b.db.execute("SELECT lt_usd,hl_usd FROM payments").fetchall()[0] == pytest.approx((q*.01, -q*.001))
        assert b.db.execute("SELECT count(*) FROM payments").fetchone()[0] == 1
        assert b.latest()[-1] == pytest.approx(CAPITAL + q*(.009 - .02 - 400*FEE))
        shock = replace(snap(end+180), lt_bid=[(103,10)], lt_ask=[(104,10)])
        assert b.record(shock.ts, {}, shock) == "CLOSE"
        assert b.account().qty == 0
        assert b.latest()[-1] == pytest.approx(CAPITAL + q*(.009 - 4.01 - 403.99*FEE))
        assert b.record(end+240, {}, snap(end+240)) == "SKIP"


def test_missing_history_depth_and_oracle():
    with closing(Book()) as b:
        assert b.record(T+120, {}, snap()) == "SKIP"
        assert b.record(T+180, HISTORY, replace(snap(T+180), hl_ask=[(100,.1)])) == "SKIP"
        assert b.record(T+240, {}, snap(T+240)) == "OPEN"
        assert b.record(T+300, {}, replace(snap(T+300), hl_bid=[(99,.1)])) == "REVIEW"
        assert b.record(T+360, {}, error="offline") == "ERROR"
        assert b.record(T+HOUR, {T+HOUR: (.001,.1,0)}, snap(T+HOUR)) == "REVIEW"
        assert b.account().qty and b.latest()[-1] is None
        assert b.account().through == T


def test_fees_and_capital_guard():
    with closing(Book()) as b:
        assert b.record(T+120, HISTORY, replace(snap(), hl_bid=[(99,20)])) == "SKIP"
        assert b.record(T+180, {}, snap(T+180)) == "OPEN"
        crash = Snapshot(T+240, 30, [(30,20)], [(31,20)], [(30,20)], [(31,20)])
        assert b.record(crash.ts, {}, crash) == "CLOSE"
        assert b.account().halted
        assert b.record(T+300, {}, snap(T+300)) == "HALT"


def test_funding_reversal_charges_short_and_closes_pair():
    end = T + HOUR
    with closing(Book()) as b:
        assert b.record(end-120, HISTORY, snap(end-120)) == "OPEN"
        qty = b.account().qty
        assert b.record(end+40, {end: (-.002, -.2, .0001)}, snap(end+40)) == "CLOSE"
        assert b.latest()[2] == "reversal"
        assert b.latest()[-1] == pytest.approx(CAPITAL - qty*(.2 + .01 + .02 + 400*FEE))


def test_cli_offline_persists_error(tmp_path, monkeypatch, capsys):
    from tbf.cbrspaper.__main__ import main

    def offline(now):
        raise OSError("offline")

    monkeypatch.setattr(market, "history", offline)
    args = ["--db", str(tmp_path / "probe.db")]
    assert main(["once", *args]) == 1
    assert main(["report", *args]) == 0
    assert capsys.readouterr().out.count("ERROR OSError offline") == 2
