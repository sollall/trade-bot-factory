import pytest

from tbf.multigap import feeds
from tbf.multigap.feeds import Market, trades


@pytest.mark.parametrize("v,msg", [
    ("edgex", {"content": {"dataType": "snapshot", "data": [{}]}}),
    ("extended", {"seq": 1, "data": [{}]}),
    ("reya", {"type": "subscribed", "contents": {"data": [{}]}}),
    ("nado", {"id": 2, "result": None}),
])
def test_ignore_initial_data(v, msg):
    assert not list(trades(v, {}, msg))


@pytest.mark.parametrize("v,msg", [
    ("edgex", {"content": {"dataType": "changed", "data": [
        dict(contractId="1", price="2", size="3", time="1200", isBuyerMaker=False, ticketId=8)]}}),
    ("extended", {"seq": 2, "data": [dict(m="1", T=1200, p=2, q=3, S="BUY", i=8, tT="TRADE")]}),
    ("reya", {"type": "channel_data", "data": [
        dict(type="ORDER_MATCH", symbol="1", timestamp=1200, price=2, qty=3, side="B", sequenceNumber=8)]}),
    ("nado", dict(type="trade", product_id=1, timestamp="1200000000",
                  price=str(2*10**18), taker_qty=str(3*10**18), is_taker_buyer=True)),
])
def test_trade_normalization(v, msg):
    m = Market(v, "1", "TEST")
    t, = trades(v, {"1": m}, msg)
    assert (t.ms, t.price, t.qty, t.buy) == (1200, 2, 3, True)


def test_units_and_missing_reference(monkeypatch):
    monkeypatch.setattr(feeds, "listings", lambda _: [
        ("1", "SNDK", 800), ("2", "kPEPE", 1), ("3", "XYZ", 2), ("4", "FOO", 4)])
    result, dropped = feeds.markets("nado", {"SNDK": ("SNDKUSDT", 100),
                                   "1000PEPE": ("1000PEPEUSDT", 1), "XYZ": ("XYZUSDT", 4)})
    assert result["1"].units == 8 and result["2"].symbol == "1000PEPEUSDT"
    assert dropped == ["XYZ"] and "4" not in result
