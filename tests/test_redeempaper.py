"""No RPC or production database access."""
import json
from contextlib import closing
from dataclasses import replace

import pytest

from tbf.redeempaper import chain
from tbf.redeempaper.__main__ import main
from tbf.redeempaper.book import Book
from tbf.redeempaper.engine import DAY, SAT, UNIT, State, step
from tbf.redeempaper.history import samples


def quote(name="mETH"):
    return next(t for t in samples() if t.name == name)


def test_weeth_four_blocks_and_queue():
    t = replace(quote(), name="weETH", tokens=5*UNIT, payout=505*UNIT//100,
                gas=10**15, data={"next": 101, "final": 99})
    assert replace(t, payout=t.payout-1).skip()
    s = State()
    assert step(s, t)[0] == "SIGNAL"
    assert step(s, after(t, 36, 3))[0] == "PENDING"
    assert step(s, after(t, 60, 5))[0] == "SIGNAL"
    assert not s.position
    assert step(s, after(t, 108, 9))[0] == "OPEN"
    d = dict(next=103, final=101, valid=1, frozen=UNIT)
    for n, update in enumerate([dict(final=100), dict(valid=0), dict(frozen=0)]):
        assert step(s, after(t, DAY, 8000+n, data=d | update))[0] == "WAIT"
    assert step(s, after(t, DAY*21, 160000, data=d, reason="停止"))[0] == "REVIEW"
    action, _, pnl = step(s, after(t, DAY*22, 170000, data=d))
    assert action == "CLOSE" and pnl == t.net(DAY*22-108, 5*UNIT) < 0


def test_weeth_quote_pause_and_metrics():
    from types import SimpleNamespace
    b = SimpleNamespace(fee=10**9)
    q = dict(wpool=[int(chain.ETHER_POOL,16)], wnft=[int(chain.ETHER_NFT,16)],
             wwrap=[0], wstop=[0], wclaims=[0], wnext=[4], wfinal=[2],
             wbuy=[5*UNIT, 10**25, 1, 2], wrate=[102*UNIT//100])
    t = chain.Tick("weETH", 100, 12345)
    chain.weeth(b, q, State(), t)
    assert t.payout == 51*UNIT//10 and t.gas == 2*10**9*1_100_000
    with closing(Book()) as book:
        assert "SIGNAL" in book.record(t)
        assert 'redeempaper_signals{route="weETH",unit="ETH"} 1' in book.metrics()
        paused = after(t)
        chain.weeth(b, q | {"wstop": [1]}, State(), paused)
        assert "CANCEL" in book.record(paused)
    with pytest.raises(ValueError):
        chain.weeth(b, q | {"wpool": [1]}, State(), t)


def after(t, seconds=48, blocks=4, **kw):
    return replace(t, ts=t.ts + seconds, block=t.block + blocks, **kw)


def test_metrics_only_include_current_entry_quote_and_bounded_action():
    t = quote()
    with closing(Book()) as book:
        assert "redeempaper_last_action{" not in book.metrics()
        book.record(t)
        body = book.metrics()
        assert 'redeempaper_last_action{route="mETH",unit="ETH",action="SIGNAL",reason="再見積もり待ち"} 1' in body
        assert f'redeempaper_net_ratio{{route="mETH",unit="ETH"}} {t.net()/t.rule.size}' in body
        book.record(after(t, reason="読取失敗 RpcError private detail"))
        body = book.metrics()
        assert 'redeempaper_last_action{route="mETH",unit="ETH",action="READ_ERROR",reason="読取失敗"} 1' in body
        assert "private detail" not in body
        assert "redeempaper_net_ratio{" not in body
        book.record(after(t, 96, 8, gas=0))
        body = book.metrics()
        assert 'redeempaper_last_action{route="mETH",unit="ETH",action="SKIP",reason="見積もり不備"} 1' in body
        assert "redeempaper_net_ratio{" not in body
        book.record(after(t, 144, 12, reason="private detail"))
        book.record(replace(quote("Stata"), reason="Balancer 停止・復旧モード"))
        body = book.metrics()
        assert 'action="SKIP",reason="その他"' in body and "private detail" not in body
        assert 'action="SKIP",reason="Balancer 停止・復旧モード"' in body


def open_position(t):
    s = State()
    assert step(s, t)[0] == "SIGNAL"
    assert step(s, after(t))[0] == "OPEN"
    return s


def test_replay_stays_separate(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(chain.Block, "read", lambda *a: pytest.fail("unexpected network"))
    assert main(["replay"]) == 0
    out = capsys.readouterr().out
    assert "+0.75244698 ETH" in out
    assert out.count(" CLOSE ") == 2
    assert "BTC原資未確認" in out and "償還枠不足" in out and "費用後の余裕不足" in out
    assert not list(tmp_path.iterdir())


def test_requote_and_expiry():
    t, s = quote(), State()
    assert step(s, t)[0] == "SIGNAL"
    assert step(s, t)[0] == "IGNORE"
    assert step(s, after(t, 24, 2))[0] == "PENDING"
    assert step(s, after(t, payout=8 * UNIT))[0] == "CANCEL"
    assert not s.position
    assert step(s, after(t, 60, 5))[0] == "SIGNAL"
    assert step(s, after(t, 181, 15))[0] == "SIGNAL"
    assert not s.position
    assert step(s, after(t, 241, 20, reason="停止"))[0] == "CANCEL"


def test_restart_keeps_held_capital_and_pnl_once(tmp_path):
    p = tmp_path / "test.sqlite"
    t, buy, waiting, close = list(samples())[:4]
    with closing(Book(p)) as book:
        assert "SIGNAL" in book.record(t)
    with closing(Book(p)) as book:
        assert "OPEN" in book.record(buy)
        assert "WAIT" in book.record(waiting)
        assert "拘束中" in book.report()
        assert 'redeempaper_last_action{route="mETH",unit="ETH",action="WAIT",reason="償還待ち"} 1' in book.metrics()
        assert "redeempaper_net_ratio{" not in book.metrics()
    with closing(Book(p)) as book:
        assert "IGNORE" in book.record(t)
        assert "CLOSE" in book.record(close)
        assert "IGNORE" in book.record(close)
        assert "決済 1" in book.report()
        assert "拘束中" not in book.report()
        assert "SKIP" in book.record(after(close, payout=t.payout, tokens=t.tokens, gas=t.gas))


def test_meth_needs_funding_and_oracle_even_when_overdue():
    t = quote()
    s = open_position(t)
    funded = t.data["requested"] + t.payout
    final = t.block + 4 + t.data["lag"]
    d = dict(t.data, funded=funded, final=final)
    for i, changed in enumerate((dict(final=final-1), dict(funded=funded-1))):
        assert step(s, after(t, DAY, 8000+i, data=d | changed))[0] == "WAIT"
    assert step(s, after(t, 3*DAY, 22000, data=d, reason="停止"))[0] == "REVIEW"
    assert s.position
    action, _, pnl = step(s, after(t, 4*DAY, 30000, data=d))
    assert action == "CLOSE" and pnl < t.net()


def test_steth_does_not_assume_par():
    t = replace(quote("stETH"), gas=10**14, tokens=9*UNIT, payout=9*UNIT)
    s = open_position(t)
    d = {"final": t.data["last"], "share_value": 7 * UNIT}
    assert step(s, after(t, DAY, 7000, data=d))[0] == "WAIT"
    action, _, pnl = step(s, after(t, DAY*7, 51000, data=dict(d, final=d["final"]+1)))
    assert action == "CLOSE" and pnl < -UNIT


def test_tbtc_must_match_wallet_and_reserve():
    t = quote("tBTC")
    assert "原資" in t.skip()
    t.data["free_sat"] = t.data["request_sat"] - 1
    assert "原資" in t.skip()
    t.data["free_sat"] += 1
    s = open_position(t)
    d = dict(scanned=t.block+20, completion_block=t.block+20, completed_wallet="other")
    assert step(s, after(t, 500, 40, data=d))[0] == "WAIT"
    d.update(scanned=t.block+50, completion_block=t.block+44, completed_wallet=t.data["wallet"])
    assert step(s, after(t, 1000, 80, data=d))[0] == "CLOSE"
    s = open_position(t)
    assert step(s, after(t, t.data["timeout"]+1000, 200000, data=d))[0] == "REVIEW"
    assert s.position


def test_tbtc_fees_and_read_only_utxo(monkeypatch):
    t = quote("tBTC")
    a = 130000000
    q = {"params": [900000,500,100000,1000000,2246400], "wallet":[17 << 96],
         "tbuy":[a*SAT+SAT-1], "eth":[1,1600,0,t.ts,1], "btc":[1,50000,0,t.ts,1]}
    class Block:
        historical = False
        ts = t.ts
        fee = 10**9
        def batch(self, calls):
            return {"w": [0, 101, 1000, 0, 0, 0, 0, 1]}
    monkeypatch.setattr(chain, "bitcoin_capacity", lambda wallet, h: a if h == 101 else 0)
    chain.tbtc(Block(), q, State(), t)
    assert t.payout == (a - a//500 - 100000) * SAT
    assert t.data["free_sat"] == a-1000
    assert t.gas == 2*10**9 * 600000 * 1600 // 50000
    assert not t.skip()
    q["btc"][3] -= 7201
    with pytest.raises(ValueError):
        chain.tbtc(Block(), q, State(), t)


def test_btc_capacity_ignores_unconfirmed_and_unrelated_outputs(monkeypatch):
    from io import BytesIO
    row = dict(txid="01"*32, vout=2, value=500000, status={"confirmed":True})
    match = chain.keccak256(b"\x01"*32 + (2).to_bytes(4, "big") + (500000).to_bytes(8, "big"))
    def get(url, timeout):
        assert url.startswith("https://blockstream.info/api/scripthash/")
        return BytesIO(json.dumps([row]).encode())
    monkeypatch.setattr(chain.urllib.request, "urlopen", get)
    wallet = "0x" + "ab"*20 + "00"*12
    assert chain.bitcoin_capacity(wallet, int.from_bytes(match,"big")) == 500000
    assert not chain.bitcoin_capacity(wallet, 1)
    row["status"]["confirmed"] = False
    assert not chain.bitcoin_capacity(wallet, int.from_bytes(match,"big"))


def test_stata_capacity_and_rearm():
    empty, good, bad = [t for t in samples() if t.name == "Stata"][:3]
    assert "枠不足" in empty.skip()
    assert "枠不足" in replace(good, data=dict(good.data, max_shares=good.tokens-1)).skip()
    assert "枠不足" in replace(good, data=dict(good.data, available=good.payout-1)).skip()
    s = State()
    assert step(s, good)[0] == "SIGNAL"
    assert step(s, after(good, 2, 10))[0] == "ATOMIC"
    assert not s.position
    assert step(s, after(good, 4, 15))[0] == "SKIP"
    assert step(s, after(bad, 7, 20))[0] == "SKIP"
    assert step(s, after(good, 10, 25))[0] == "SIGNAL"


def test_degraded_rpc_isolated(tmp_path, monkeypatch):
    from tbf.redeempaper import __main__ as cli
    def fake(net, states):
        if net == "ethereum":
            raise OSError("offline")
        return [replace(quote("Stata"), ts=int(cli.time.time()), reason="停止")]
    monkeypatch.setattr(cli, "Block", lambda n: n)
    monkeypatch.setattr(cli, "observe", fake)
    p = tmp_path / "test.sqlite"
    assert cli.main(["once", "--db", str(p)]) == 1
    with closing(Book(p)) as book:
        assert "offline" in book.report()
        assert "停止" in book.report()


def test_outage_cancels_signal_but_never_a_position():
    t = quote()
    with closing(Book()) as book:
        book.record(t)
        book.fault("ethereum", t.ts, "offline", chain.ROUTES["ethereum"])
        assert "SIGNAL" in book.record(after(t))
        assert "OPEN" in book.record(after(t, 96, 8))
        book.fault("ethereum", t.ts + 120, "offline", chain.ROUTES["ethereum"])
        assert book.states()["mETH"].position


def test_stata_expiry_shorter_than_ordinary_observation():
    t = next(v for v in samples() if v.name == "Stata" and not v.skip())
    s = State()
    assert step(s, t)[0] == "SIGNAL"
    assert step(s, after(t, 24, 96))[0] == "SIGNAL"


def test_chain_guards(monkeypatch):
    with pytest.raises(ValueError):
        chain.Block.read(None, "eth_sendRawTransaction", [])
    with pytest.raises(ValueError):
        chain.full_quote([1, chain.MIN_SQRT, 0, 0])
    monkeypatch.setattr(chain.Block, "read", lambda *a: dict(number="0x01",timestamp="0x01",
                                                           hash="0xabc",baseFeePerGas="0x01"))
    with pytest.raises(ValueError, match="時刻"):
        chain.Block("ethereum")
    with pytest.raises(ValueError):
        chain.Block("ethereum", 2)
