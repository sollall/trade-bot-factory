"""割安の見張り (tbf/lstdip)。通信はしない"""

import dataclasses
import json
import re
import threading
import time
from pathlib import Path

import pytest

from tbf.lstdip import engine as e
from tbf.lstdip.__main__ import load
from tbf.lstdip import fair
from tbf.lstdip.account import Account, Sig
from tbf.lstdip.chain import Chain, Route, RpcError, Snapshot, decode_multicall, encode_multicall
from tbf.lstdip.report import metrics, report
from tbf.lstdip.store import Store
from tbf.lstdip.watcher import Watcher

R = e.Rules()
D0 = 20000 * e.DAY
ROUTE = Route("ethereum", "0x" + "11" * 20, "curve", "cbETH", "WETH", "0x" + "22" * 20, "0x" + "33" * 20, 18, 18, 1, "ETH")
OTHER = dataclasses.replace(ROUTE, pool="0x" + "44" * 20, asset="wstETH", asset_addr="0x" + "66" * 20)
TWIN = dataclasses.replace(ROUTE, pool="0x" + "77" * 20)  # 同じ組の別のプール


def test_reference_ignores_today_and_needs_three_days():
    day = D0 // e.DAY
    daily = {day - 1: [1.0, 1.0, 9.0], day - 2: [1.02], day - 3: [1.01], day: [0.5], day - 8: [7.0]}
    assert e.reference(daily, D0 + 100, R) == 1.01
    del daily[day - 3]
    assert e.reference(daily, D0 + 100, R) is None


def test_buy_needs_full_size_discount_after_delay():
    assert e.on_flat(1000, 0.019, 0.019, None, 0, R).action == "none"
    assert e.on_flat(1000, 0.021, 0.001, None, 0, R).action == "signal"
    assert e.on_flat(1000, 0.021, 0.021, None, 900, R).action == "none"  # 前の合図から 120 秒たっていない
    sig = e.Signal(1000, 1.0, 5.0, 0.03)
    assert e.on_flat(1023, 0.03, 0.03, sig, 1000, R).action == "wait"
    assert e.on_flat(1024, 0.03, 0.02, sig, 1000, R).action == "open"
    assert e.on_flat(1024, 0.03, 0.0199, sig, 1000, R).action == "missed"
    assert e.on_flat(1024, 0.03, None, sig, 1000, R).action == "missed"


def test_sell_waits_delay_and_resets():
    p = e.Position(0, 1.0, 9.8, 10.0, 3000, 1.0)
    assert e.on_position(10, 9.96, p, R).action == "hold"
    assert e.on_position(20, 9.98, p, R).action == "exit_wait"
    assert e.on_position(30, 9.96, p, R).action == "hold"  # 戻りが続かなければ数え直す
    assert e.on_position(40, 9.98, p, R).action == "exit_wait"
    assert e.on_position(64, 9.98, p, R).action == "close"
    assert e.on_position(R.max_hold_sec, 5.0, p, R).action == "timeout"
    assert e.on_position(R.max_hold_sec, None, p, R).action == "stuck"
    assert e.pnl_usd(p, 9.98, 2.0) == pytest.approx(0.18 * 3000 - 3)


def test_multicall_roundtrip():
    data = encode_multicall([(ROUTE.pool, "0x12345678"), (ROUTE.pool, "0x" + "ab" * 40)])
    assert (len(data) - 10) % 64 == 0 and data.startswith("0x82ad56cb")
    w = lambda v: f"{v:064x}"  # noqa: E731
    one = w(1) + w(0x40) + w(32) + w(7)
    bad = w(0) + w(0x40) + w(0)
    assert decode_multicall("0x" + w(0x20) + w(2) + w(0x40) + w(0x40 + len(one) // 2) + one + bad) == [(True, "0x" + w(7)), (False, "0x")]


def test_v3_partial_fill_is_not_a_quote():
    r = dataclasses.replace(ROUTE, kind="v3", asset_i=1)
    w = lambda v: f"{v % (1 << 256):064x}"  # noqa: E731
    assert r.decode("buy", 1.0, False, "0x" + w(10**18) + w(-2 * 10**18)) == 2.0
    assert r.decode("buy", 1.0, False, "0x" + w(10**17) + w(-2 * 10**18)) is None  # 在庫切れで一部しか払えていない


class FakeChain:
    """price(ts, route) で値段が決まる。price None は売り買いできない"""

    name = "ethereum"

    def __init__(self):
        self.ts, self.price, self.fail, self.fee = D0, {}, False, 0.0
        self.gwei = 1.0
        self.rate, self.sell, self.past = 1.0, {}, {}  # past: (プール, 日) → 過去に全額を売ったときの損

    def head(self):
        return self.ts

    def base_fee(self, block=None):
        return self.gwei

    def block_at(self, ts, tolerance, near=None):
        return int(ts)

    def call_many(self, calls, block=None):
        if self.rate is None:
            raise RpcError("down")
        return [(True, f"0x{int(self.rate * 10**18):064x}")] * len(calls)

    def read(self, quotes, block=None):
        if self.fail:
            raise RpcError("down")
        out = []
        for r, side, amt in quotes:
            if r.asset in ("WETH", "WBTC"):
                out.append(amt * (3000 if r.asset == "WETH" else 90000))
                continue
            p = self.price.get(r.pool, 1.0) if block is None else 1.0
            if side == "sell" and block is None:
                p = self.sell.get(r.pool, p)
            if side == "sell" and block is not None and amt > 0.1:
                p = 1 - self.past.get((r.pool, block // e.DAY), 0.0)
            out.append(None if p is None else (amt / p if side == "buy" else amt * p) * (1 - self.fee))
        return Snapshot(self.ts if block is None else block, out)


@pytest.fixture
def world():
    ch, st = FakeChain(), Store(":memory:")
    w = Watcher(ch, ch, [ROUTE, OTHER], st, [5000], 400_000, 1.0, say=lambda m: None)
    assert w.backfill() == (42, True) and w.backfill() == (0, True)  # 2 回目は読み直さない
    return ch, st, w


def step(ch, w, sec, price):
    ch.ts += sec
    ch.price[ROUTE.pool] = price
    w.tick()


def test_round_trip_records_profit(world):
    ch, st, w = world
    step(ch, w, 12, 1.0)
    assert not st.rows("SELECT * FROM signals")
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.96)
    (t,) = st.rows("SELECT * FROM trades")
    assert t["disc"] == pytest.approx(0.04) and t["paid"] == pytest.approx(5000 / 3000)
    step(ch, w, 12, 0.999)
    step(ch, w, 24, 0.998)
    (t,) = st.rows("SELECT * FROM trades")
    gas = 2 * 400_000 * 2e-9 * 3000
    assert t["reason"] == "close" and t["pnl_usd"] == pytest.approx(5000 * (0.998 / 0.96 - 1) - gas)
    assert t["sold_pool"] == ROUTE.pool and t["spot_pnl_usd"] == pytest.approx(t["pnl_usd"])  # ドル価格は動いていない
    assert "決済 1 回" in report(st, [5000])


def test_reference_is_free_of_pool_fee():
    ch, st = FakeChain(), Store(":memory:")
    ch.fee = 0.003
    w = Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    w.backfill()
    assert w.ref(ROUTE, D0) == pytest.approx(1.0)


def test_position_survives_restart_and_dead_pool_counts_as_loss(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    w = Watcher(ch, ch, [ROUTE, OTHER], st, [5000], 400_000, 1.0, say=lambda m: None)
    assert len(w.pos) == 1
    ch.ts += int(R.max_hold_sec)
    w.backfill()
    step(ch, w, 0, None)
    (t,) = st.rows("SELECT * FROM trades")
    assert t["close_ts"] is None and t["reason"] == "stuck"
    assert "いま売ると -5004.8 ドル (うち売り先なし 1 件)" in report(st, [5000])


def test_rpc_failure_keeps_state(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    ch.fail = True
    with pytest.raises(RpcError):
        w.tick()
    ch.fail = False
    step(ch, w, 24, 0.97)
    assert len(st.rows("SELECT * FROM trades")) == 1


def test_block_at_with_changed_block_time():
    class C(Chain):
        def read(self, quotes, block=None):  # 1000 番から 1 ブロック 0.2 秒、その前は 2 秒
            assert block > 1  # 過去へ行き過ぎると Multicall がまだ無い
            return Snapshot(int(5000 + (block - 5000) * (0.2 if block >= 5000 else 2)), [])

    c = C("base", [])
    assert abs(c.read([], c.block_at(1000, 5, near=20000)).ts - 1000) <= 5


def test_config_loads():
    cfg = load("lstdip.toml")
    assert {r.unit for r in cfg["routes"]} == {"ETH", "BTC"}  # ドル系は入れない (docs/lstdip.md)


def test_empty_side_price_is_not_a_reference():
    """買う側の在庫が空の日は値段が何倍にも飛ぶ (2026-11 の weETH で実際にあった)。基準にしない"""
    ch, st = FakeChain(), Store(":memory:")
    w = Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    w._save_prices([ROUTE], D0 - 100, [0.05 / 2.96, 0.05 * 1.1068])
    assert not st.rows("SELECT * FROM prices")
    w._save_prices([ROUTE], D0 - 100, [0.05 / 1.1001, 0.05 * 1.0999])
    assert st.rows("SELECT price FROM prices")[0]["price"] == pytest.approx(1.1)


def test_no_reference_is_reported_as_failure():
    ch, st = FakeChain(), Store(":memory:")
    w = Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    with pytest.raises(RpcError):
        w.tick()
    assert "見張れていない 1 通り" in report(st, [5000])


def test_open_position_survives_config_changes(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    new = dataclasses.replace(ROUTE, pool="0x" + "55" * 20)
    w = Watcher(ch, ch, [OTHER, new], st, [20000], 400_000, 1.0, say=lambda m: None)
    assert w.backfill() == (42, True)  # 足したプールだけ、過去の値段を読む
    step(ch, w, 12, 1.0)
    step(ch, w, 24, 1.0)
    assert st.rows("SELECT reason FROM trades")[0]["reason"] == "close"
    assert "== 1 回 $5000" in report(st, [20000])


def test_signal_lost_by_restart_is_counted(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    assert "結果を見られなかった合図 1 回" in report(st, [5000])


class PostChain(Chain):
    limit = 3

    def _post(self, urls, method, params):
        w = lambda v: f"{v:064x}"  # noqa: E731
        if method == "eth_blockNumber":
            return "0x10"
        n = int(params[0]["data"][10 + 64 : 10 + 128], 16)
        if n > self.limit + 1:
            raise RpcError("out of gas", refused=True)
        body = [w(1) + w(0x40) + w(32) + w(self.ts if i == 0 else 10**18) for i in range(n)]
        return "0x" + w(0x20) + w(n) + "".join(w(32 * n + 128 * i) for i in range(n)) + "".join(body)


def test_read_splits_when_node_refuses_and_rejects_stale_block():
    c = PostChain("arbitrum", ["a", "b"], batch=25)
    c.ts = int(time.time())
    assert c.read([(ROUTE, "buy", 1.0)] * 10).out == [1.0] * 10
    c.ts -= 1000
    with pytest.raises(RpcError):
        c.read([(ROUTE, "buy", 1.0)])
    assert c.rpcs == ["b", "a"]


@pytest.mark.parametrize("raw", ["0x1234", "0xzz"])
def test_garbage_response_is_rpc_error(raw):
    class C(Chain):
        def _post(self, urls, method, params):
            return "0x10" if method == "eth_blockNumber" else raw

    with pytest.raises(RpcError):
        C("base", ["a"]).read([(ROUTE, "buy", 1.0)])


def test_loop_keeps_watching_when_archive_is_down(tmp_path, monkeypatch):
    from tbf.lstdip import __main__ as m

    ticks, stop = [], threading.Event()

    class W:
        routes = [ROUTE]

        def usd_fresh(self):
            return True

        def backfill(self, budget_sec):
            raise RpcError("archive down")

        def tick(self):
            ticks.append(1)
            stop.set()

    monkeypatch.setattr(m, "watcher_of", lambda *a: W())
    m.loop({"poll_interval_sec": 5, "bot": "lstdip-ethereum"}, "ethereum", str(tmp_path / "x.sqlite"), stop)
    assert ticks == [1]


def test_slow_first_backfill_gets_several_days_before_the_deadline(monkeypatch):
    import tbf.lstdip.watcher as module

    ch, st = FakeChain(), Store(":memory:")
    w = Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    clock = iter(range(30))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    assert w.backfill(budget_sec=7) == (7, False)
    assert w.ref(ROUTE, D0) == 1.0
    assert len(st.rows("SELECT DISTINCT day FROM filled")) == 7
    assert w.backfill(budget_sec=7) == (7, False)
    assert len(st.rows("SELECT ts FROM prices")) == 14  # 次回も同じ時刻を読んで回数だけ増やさない


def test_backfill_reads_today_from_live_rpc():
    c = FakeChain()
    read, seen = c.read, []
    c.read = lambda q, block=None: (seen.append(block), read(q, block))[1]
    w = Watcher(c, c, [ROUTE], Store(":memory:"), [5000], 400_000, 1.0, say=lambda m: None)
    w.backfill()
    assert seen[0] is None


@pytest.mark.parametrize("raw", ["0xzz", [], {"baseFeePerGas": None}])
def test_bad_head_and_base_fee_are_rpc_errors(raw):
    class C(Chain):
        def _post(self, urls, method, params):
            return raw

    for f in (C("base", ["a"]).head, C("base", ["a"]).base_fee):
        with pytest.raises(RpcError):
            f()


def test_removed_route_leaves_status(world):
    ch, st, w = world
    step(ch, w, 12, None)
    assert "見張れていない 1 通り" in report(st, [5000])
    Watcher(ch, ch, [OTHER], st, [5000], 400_000, 1.0, say=lambda m: None)
    assert "見張れていない" not in report(st, [5000])


def test_metrics_count_open_loss(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    text = metrics(st, {"ethereum": 1.0})
    assert 'lstdip_last_ok_timestamp_seconds{chain="ethereum"} 1.0' in text
    assert 'lstdip_trades_open{size="5000"} 1' in text
    assert 'lstdip_pnl_usd{size="5000"} -5004.8' in text  # まだ一度も売値を読めていないうちは全損で数える


def twin_world():
    ch, st = FakeChain(), Store(":memory:")
    w = Watcher(ch, ch, [ROUTE, TWIN], st, [5000], 400_000, 1.0, say=lambda m: None)
    w.backfill()
    return ch, st, w


def test_sells_in_the_best_pool_of_the_same_pair():
    ch, st, w = twin_world()
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)  # 買ったプールは安いまま。もう一方は 1.0
    step(ch, w, 12, 0.80)
    step(ch, w, 24, 0.80)
    (t,) = st.rows("SELECT * FROM trades")
    assert t["reason"] == "close" and t["sold_pool"] == TWIN.pool
    assert t["sold"] == pytest.approx(t["got"]) and t["own_out"] == pytest.approx(t["got"] * 0.80)
    assert "別のプールで売った 1 回" in report(st, [5000])


def test_other_pair_is_not_a_venue(world):
    assert world[2]._venues(ROUTE) == [ROUTE]


def test_native_and_wrapped_eth_are_the_same_pair():
    from tbf.lstdip.watcher import WETH, pair

    a = dataclasses.replace(ROUTE, quote_addr="0x" + "ee" * 20)
    assert pair(a) == pair(dataclasses.replace(ROUTE, quote_addr=WETH))


@pytest.mark.parametrize("back, action", [(0.951, "open"), (0.949, "thin"), (None, "thin")])
def test_thin_exit_is_not_bought(world, back, action):
    ch, st, w = world
    ch.sell[ROUTE.pool] = back  # 0.97 で買うので、0.9506 より安くしか売れないなら見送る
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    assert st.rows("SELECT result FROM signals")[0]["result"] == action
    assert len(st.rows("SELECT * FROM trades")) == (action == "open")


@pytest.mark.parametrize("rate, action", [(1.0, "open"), (1.009, "open"), (1.02, "stale"), (0.98, "rich"), (None, "norate"), (9.0, "norate")])
def test_redemption_value_gate(world, rate, action):
    ch, st, w = world
    ch.rate = rate
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    assert st.rows("SELECT result FROM signals")[0]["result"] == action
    assert ("見送った" in report(st, [5000])) == (action != "open")


def test_spot_pnl_includes_eth_price_move():
    p = e.Position(0, 1.0, 9.8, 10.0, 3000, 1.0)
    assert e.pnl_usd(p, 10.0, 2.0) == pytest.approx(597)
    assert e.spot_pnl_usd(p, 10.0, 2700, 2.0) == pytest.approx(27000 - 29400 - 3)


def test_open_loss_uses_current_usd(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    w.usd = {"ETH": 1500.0, "BTC": 90000.0}  # 建玉のあいだに半値になった
    step(ch, w, 12, 0.97)
    text = metrics(st, {})
    assert 'lstdip_pnl_usd{size="5000"} -4.8' in text
    assert float(text.split('lstdip_spot_pnl_usd{size="5000"} ')[1].split()[0]) == pytest.approx(-2504.8, abs=0.1)


def test_old_database_is_upgraded_and_old_trades_are_kept_apart(tmp_path):
    import sqlite3

    from tbf.lstdip import store

    db = sqlite3.connect(tmp_path / "x.sqlite")
    db.executescript(store.SCHEMA)
    db.execute("INSERT INTO trades(route,size,open_ts,ref,paid,got,usd,disc,open_gas_usd) VALUES (?,5000,?,1,1.6,1.65,3000,.03,1)", (ROUTE.key, D0))
    db.execute("INSERT INTO routes VALUES (?,?)", (ROUTE.key, __import__("json").dumps(dataclasses.asdict(ROUTE))))
    db.commit()
    st, ch = Store(tmp_path / "x.sqlite"), FakeChain()
    Store(tmp_path / "x.sqlite")  # 2 回目は何も足さない
    w = Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    w.backfill()
    step(ch, w, 12, 1.0)
    step(ch, w, 24, 1.0)
    text = report(st, [5000])
    assert "前の決まりで買った 1 件" in text and "決済 0 回 合計 +0.0" in text


def test_every_configured_token_has_a_redemption_value():
    names = {x.upper() for r in load("lstdip.toml")["routes"] for x in (r.asset, r.quote)}
    assert names <= fair.PAR | set(fair.RATES)
    assert fair.fair_price(dataclasses.replace(ROUTE, asset="rETH", quote="osETH"), {"RETH": 1.2, "OSETH": 1.0}) == pytest.approx(1.2)
    assert fair.fair_price(dataclasses.replace(ROUTE, asset="rETH"), {}) is None


DAY0 = D0 // e.DAY


def test_big_enough_uses_median_of_past_days():
    assert e.big_enough([0.001, 0.003, 0.5], R)  # 1 日だけ薄いのは許す
    assert not e.big_enough([0.001, 0.004, 0.5], R)
    assert not e.big_enough([0.001], R)


@pytest.mark.parametrize("thin_days, result", [(1, "open"), (2, "small")])
def test_pool_that_is_usually_thin_is_excluded(world, thin_days, result):
    ch, st, w = world
    ch.past = {(ROUTE.pool, DAY0 - k): 0.05 for k in range(1, thin_days + 1)}
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    assert st.rows("SELECT result FROM signals")[0]["result"] == result
    assert ("いま対象外 1 通り" in report(st, [5000])) == (result == "small")
    assert ('lstdip_excluded_routes{size="5000"} 1' in metrics(st, {})) == (result == "small")


def test_pool_returns_when_depth_recovers(world):
    ch, st, w = world
    ch.past = {(ROUTE.pool, DAY0 - k): 0.05 for k in (1, 2)}
    step(ch, w, 12, 1.0)
    assert (ROUTE.key, 5000) in w.small
    step(ch, w, 2 * e.DAY, 1.0)  # 前の 3 日のうち 2 日は厚い
    assert (ROUTE.key, 5000) not in w.small and not st.rows("SELECT * FROM excluded")


def test_thin_pool_is_kept_when_its_twin_is_deep():
    ch, st, w = twin_world()
    ch.past = {(ROUTE.pool, DAY0 - k): 0.05 for k in (1, 2, 3)}
    step(ch, w, 12, 1.0)
    assert not w.small


def test_size_read_failure_keeps_yesterdays_choice_and_retries(world):
    ch, st, w = world
    step(ch, w, 12, 1.0)
    assert not w.small
    good, w._measure = w._measure, lambda d: (_ for _ in ()).throw(RpcError("down"))
    step(ch, w, e.DAY, 1.0)
    assert not w.small and w.sized == DAY0
    w._measure = good
    step(ch, w, 601, 1.0)
    assert w.sized == DAY0  # 1 時間は読み直さない
    w.sizes_try = 0.0
    step(ch, w, 601, 1.0)
    assert w.sized == DAY0 + 1


def test_unmeasured_pools_are_not_bought(world):
    ch, st, w = world
    w._measure = lambda d: (_ for _ in ()).throw(RpcError("down"))
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    assert st.rows("SELECT result FROM signals")[0]["result"] == "small"


def test_excluded_pool_with_open_position_is_still_sold(world):
    ch, st, w = world
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    ch.past = {(ROUTE.pool, DAY0 + k): 0.05 for k in (0, 1, 2)}
    step(ch, w, 3 * e.DAY, 0.97)
    assert (ROUTE.key, 5000) in w.small and len(w.pos) == 1
    step(ch, w, 12, 1.0)
    step(ch, w, 24, 1.0)
    assert st.rows("SELECT reason FROM trades")[0]["reason"] == "close"


def test_size_failure_stops_at_first_day(world):
    ch, st, w = world
    days = []
    w._measure = lambda d: (days.append(d), (_ for _ in ()).throw(RpcError("down")))
    step(ch, w, 12, 1.0)
    step(ch, w, 601, 1.0)
    assert len(days) == 1


def test_missing_quote_is_measured_again(world):
    ch, st, w = world
    ch.past = {(ROUTE.pool, DAY0 - k): 1.0 for k in (1, 2, 3)}  # 全額の売り見積もりが取れなかった
    step(ch, w, 12, 1.0)
    assert (ROUTE.key, 5000) in w.small
    ch.past = {}
    step(ch, w, e.DAY, 1.0)
    assert (ROUTE.key, 5000) not in w.small


def test_everything_is_excluded_until_measured(world):
    assert 'lstdip_excluded_routes{size="5000"} 2' in metrics(world[1], {})


def test_rate_failure_is_retried_slowly_and_logged_once(world):
    ch, st, w = world
    says, calls, real = [], [], ch.call_many
    w.say = says.append
    ch.rate = None
    ch.call_many = lambda *a: (calls.append(1), real(*a))[1]
    for _ in range(5):
        w._update_rates(None)
    assert len(calls) == 1 and len(says) == 1
    w.rates_try -= 61
    w._update_rates(None)
    assert len(calls) == 2 and len(says) == 1
    ch.rate = 1.0
    w.rates_try -= 61
    w._update_rates(None)
    assert w.rates


def test_stale_rates_are_dropped_after_an_hour(world):
    ch, st, w = world
    w._update_rates(None)
    ch.rate = None
    w.rates_at -= 3601
    w.rates_try = w.rates_at
    w._update_rates(None)
    assert not w.rates


def test_dead_archive_endpoint_moves_to_the_back(monkeypatch):
    import io
    import urllib.request

    seen = []

    def fake(req, timeout):
        seen.append(req.full_url)
        if "dead" in req.full_url:
            raise TimeoutError("timeout")
        return io.BytesIO(b'{"result":"0x10"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    c = Chain("base", ["http://live"], ["http://dead", "http://ok"])
    for _ in range(3):
        assert c._post(c.archive_rpcs, "eth_x", []) == "0x10"
    assert seen == ["http://dead", "http://ok", "http://ok", "http://ok"]


def test_many_threads_can_upgrade_the_same_database(tmp_path):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    from tbf.lstdip import store

    db = sqlite3.connect(tmp_path / "x.sqlite")
    db.execute("PRAGMA journal_mode=WAL")  # 動いている DB は前の版が WAL にしてある
    db.executescript(store.SCHEMA)
    db.close()
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda _: Store(tmp_path / "x.sqlite").rows("SELECT rules FROM trades"), range(24)))


@pytest.mark.parametrize("gwei, result", [(50.0, "open"), (60.0, "gas")])
def test_not_bought_when_gas_eats_the_expected_profit(world, gwei, result):
    ch, st, w = world
    ch.gwei = gwei  # 3% 安の 5,000 ドルは、戻れば約 139 ドル。往復のガス代は (gwei + 1) x 2.4 ドル
    step(ch, w, 12, 0.97)
    step(ch, w, 24, 0.97)
    assert st.rows("SELECT result FROM signals")[0]["result"] == result
    assert ("ガス代で負ける 1 回" in report(st, [5000])) == (result == "gas")


def test_sizes_per_chain_and_old_config(tmp_path):
    cfg = load("lstdip.toml")
    assert {c["name"]: c["sizes_usd"] for c in cfg["chains"]} == {"ethereum": [20000], "arbitrum": [5000], "base": [5000]}
    assert cfg["sizes_usd"] == [5000, 20000]
    old = "\n".join(x for x in open("lstdip.toml").read().splitlines() if not x.startswith("sizes_usd"))
    (tmp_path / "old.toml").write_text("sizes_usd = [5000, 20000]\n" + old)  # サーバーに写してある前の形
    assert all(c["sizes_usd"] == [5000, 20000] for c in load(str(tmp_path / "old.toml"))["chains"])
    (tmp_path / "bad.toml").write_text(old)
    with pytest.raises(SystemExit):
        load(str(tmp_path / "bad.toml"))


def test_newest_day_is_measured_first(world):
    ch, st, w = world
    days = []
    w._measure = days.append
    step(ch, w, 12, 1.0)
    assert days == [DAY0 - 1, DAY0 - 2, DAY0 - 3]


# ---- チェーンごとに別の bot として動かす ----


def test_one_chain_config_watches_only_that_chain():
    every = load("lstdip.toml")
    parts = [load("lstdip.toml", c) for c in ("ethereum", "arbitrum", "base")]
    assert [p["bot"] for p in parts] == ["lstdip-ethereum", "lstdip-arbitrum", "lstdip-base"] and every["bot"] == "lstdip"
    assert [p["sizes_usd"] for p in parts] == [[20000], [5000], [5000]]
    assert sum(len(p["routes"]) for p in parts) == len(every["routes"])
    assert all({r.chain for r in p["routes"]} == set(p["watch"]) for p in parts)
    # ドル価格と交換比率を読むため、ethereum の接続先は残る
    assert all("ethereum" in {c["name"] for c in p["chains"]} for p in parts)
    with pytest.raises(SystemExit, match="設定に無い"):
        load("lstdip.toml", "solana")


def _old_records(path):
    """前の lstdip の記録。Ethereum と Base に 1 件ずつ建玉がある"""
    st = Store(path)
    base = dataclasses.replace(ROUTE, chain="base")
    for i, r in enumerate((ROUTE, base)):
        st.add_price(r.key, D0, 1.1 + i)
        st.run("INSERT INTO trades(route,size,open_ts,ref,paid,got,usd,disc,open_gas_usd,rules,last_mark,usd_now) VALUES (?,5000,?,1.1,1,1,3000,.03,1,2,1,3000)", r.key, D0)
        st.run("INSERT INTO signals(route,size,ts) VALUES (?,5000,?)", r.key, D0)
        st.run("INSERT INTO gaps VALUES (?,5000,?,.03,.03)", r.key, D0)
        st.run("INSERT INTO filled VALUES (?,1,6)", r.key)
        st.run("INSERT INTO sizes VALUES (?,5000,1,.001)", r.key)
        st.run("INSERT INTO routes VALUES (?,?)", r.key, __import__("json").dumps(dataclasses.asdict(r)))
        st.run("INSERT INTO excluded VALUES (?,5000)", r.key)
        st.run("INSERT INTO status VALUES (?,1,1,1)", r.key)
        st.run("INSERT INTO account(chain, started_ts, capital, peak, max_dd) VALUES (?,1,5000,5000,0)", r.chain)
        st.poll(r.chain, D0)
    return st


def test_split_bot_takes_over_only_its_own_chain(tmp_path):
    from tbf.lstdip.store import adopt

    old, new = tmp_path / "old.sqlite", tmp_path / "new" / "x.sqlite"
    new.parent.mkdir()
    alive = _old_records(old)  # 開いたまま = まだ -wal にしか無い記録がある
    assert (tmp_path / "old.sqlite-wal").stat().st_size > 0
    before = old.read_bytes()
    assert adopt(old, new, "base") is True
    assert old.read_bytes() == before and [f.name for f in new.parent.iterdir()] == ["x.sqlite"]
    st = Store(new)
    tables = [x[0] for x in st.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert len(tables) == 11
    for t in tables:
        col = "chain" if t in ("polls", "account") else "route"
        assert [x[0].split(":")[0] for x in st.rows(f"SELECT {col} FROM {t}")] == ["base"], t
        assert alive.rows(f"SELECT COUNT(*) FROM {t}")[0][0] == 2  # 元は減らない
    assert "lstdip_trades_open{size=\"5000\"} 1" in metrics(st, {})
    # 建玉は続きから見る
    ch = FakeChain()
    ch.name = "base"
    w = Watcher(ch, ch, [dataclasses.replace(ROUTE, chain="base")], st, [5000], 400_000, 1.0, say=lambda m: None)
    assert len(w.pos) == 1
    # 2 回目からは写さない (新しい記録を古いもので上書きしない)
    st.run("DELETE FROM trades")
    assert adopt(old, new, "base") is False and not Store(new).rows("SELECT * FROM trades")
    assert adopt(tmp_path / "none.sqlite", tmp_path / "y.sqlite", "base") is False and not (tmp_path / "y.sqlite").exists()


def test_split_bot_refuses_while_the_old_one_is_running(tmp_path):
    import fcntl

    from tbf.lstdip.store import adopt

    old, new = tmp_path / "old.sqlite", tmp_path / "new.sqlite"
    _old_records(old)
    with open(f"{old}.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(SystemExit, match="まだ使われている"):
            adopt(old, new, "base")
        assert not new.exists()
    assert adopt(old, new, "base") is True


def test_adopt_reads_a_folder_it_cannot_write(tmp_path):
    """サーバーでは前の記録のフォルダに書けない (ProtectSystem=strict)"""
    import os

    from tbf.lstdip.store import adopt

    if os.geteuid() == 0:
        pytest.skip("root は何にでも書ける")
    d = tmp_path / "old"
    _old_records(d / "x.sqlite").db.close()
    d.chmod(0o500)
    try:
        assert adopt(d / "x.sqlite", tmp_path / "new.sqlite", "ethereum") is True
    finally:
        d.chmod(0o700)


def test_run_watches_one_chain_and_adopts(tmp_path, monkeypatch):
    from tbf.lstdip import __main__ as m

    _old_records(tmp_path / "old.sqlite").db.close()
    monkeypatch.setenv("LSTDIP_ADOPT", str(tmp_path / "old.sqlite"))
    monkeypatch.delenv("LSTDIP_METRICS_PORT", raising=False)
    monkeypatch.setattr(m.signal, "signal", lambda *a: None)
    monkeypatch.setattr(m, "LAST_OK", {})
    seen = []
    monkeypatch.setattr(m, "loop", lambda cfg, name, db, stop: seen.append(name))
    m.run(load("lstdip.toml", "base"), str(tmp_path / "b" / "x.sqlite"))
    assert seen == ["base"] and set(m.LAST_OK) == {"base"}
    assert [x["route"].split(":")[0] for x in Store(tmp_path / "b" / "x.sqlite").rows("SELECT route FROM trades")] == ["base"]


def test_report_does_not_create_an_empty_database(tmp_path, monkeypatch):
    from tbf.lstdip import __main__ as m

    monkeypatch.setenv("LSTDIP_DB", str(tmp_path / "x.sqlite"))
    monkeypatch.setattr("sys.argv", ["lstdip", "report", "--chain", "base"])
    with pytest.raises(SystemExit, match="まだ無い"):
        m.main()
    assert not (tmp_path / "x.sqlite").exists()


def test_dashboard_uses_metrics_that_exist(tmp_path):
    import json
    import re
    from pathlib import Path

    page = json.loads(Path("deploy/monitoring/grafana/dashboards/lstdip.json").read_text())
    names = {n for p in page["panels"] for t in p.get("targets", []) for n in re.findall(r"\blstdip_[a-z_]+", t["expr"])}
    st = _old_records(tmp_path / "x.sqlite")
    Account(st, "base", 5000).observe(1, {"ETH": 3000.0})
    text = metrics(st, {"base": 1.0})
    assert {"lstdip_account_closed_pnl_usd", "lstdip_account_closed_pnl_ex_move_usd", "lstdip_account_closed_pnl_at_trade_usd"} <= names
    assert len(names) == 12 and all(f"\n{n}{{" in text or f"\n{n} " in text for n in names), names


def test_metrics_show_zero_before_the_first_trade():
    text = metrics(Store(":memory:"), {}, [5000])
    for n in ("excluded_routes", "trades_open", "trades_closed", "pnl_usd", "spot_pnl_usd"):
        assert f'\nlstdip_{n}{{size="5000"}} 0' in text, n


# ---- paper 口座 (Bot 一覧) ----
GAS = 400_000 * 2e-9 * 3000


def _bot(st, now, name, errors=None, ok=D0):
    text = metrics(st, {"ethereum": ok}, [5000], errors or {}, now=now)
    m = re.search(rf'^tbf_bot_{name}{{mode="paper",bot="lstdip-ethereum"[^}}]*}} (.+)$', text, re.M)
    return float(m[1]) if m else None


def _both(ch, w, sec, a, b):
    ch.price[OTHER.pool] = b
    step(ch, w, sec, a)


def _mine(st):
    return st.rows("SELECT * FROM trades WHERE account_cost IS NOT NULL")


def test_account_orders_the_cheapest_at_the_signal_not_at_the_fill(world):
    ch, st, w = world
    step(ch, w, 12, 1.0)
    assert _bot(st, D0, "equity_usd") == 5000 and _bot(st, D0, "position_qty") is None
    _both(ch, w, 12, 0.95, 0.96)
    _both(ch, w, 24, 0.96, 0.94)  # 後から見れば OTHER のほうが安いが、注文はもう出している
    assert len(st.rows("SELECT * FROM trades")) == 2  # 見張りは両方とも記録する
    (t,) = _mine(st)
    assert t["route"] == ROUTE.key and t["account_cost"] == pytest.approx(5)
    assert _bot(st, D0, "equity_usd") is None  # 買った直後は、まだ売値を読んでいない
    assert _bot(st, D0, "position_qty") == pytest.approx(t["got"])
    _both(ch, w, 12, 1.0, 1.0)
    _both(ch, w, 24, 1.0, 1.0)
    # 売り買い 2 回と、両替 2 回のガス代
    assert _bot(st, D0, "equity_usd") == pytest.approx(5000 / 0.96 - 5 - 4 * GAS)
    assert _bot(st, D0, "position_qty") is None
    assert "決済 1 回" in report(st, [5000]).splitlines()[2]


def test_account_separates_market_move_and_spread_after_costs(world):
    ch, st, w = world
    msgs = []
    w.say = msgs.append
    step(ch, w, 12, 0.96)
    step(ch, w, 36, 0.96)
    w.usd["ETH"] = 1500
    step(ch, w, 12, 1.0)
    step(ch, w, 24, 1.0)
    # 売り時のガス代のドル換算も半分。値動きなしの数字でも、払ったガス代は同じ。
    net = 2500 / 0.96 - 5000 - 5 - 3 * GAS
    fixed = 5000 / 0.96 - 5000 - 5 - 3 * GAS
    text = metrics(st, {"ethereum": ch.ts}, now=ch.ts)
    for suffix, expected in [("", net), ("_ex_move", fixed)]:
        line = next(line for line in text.splitlines() if line.startswith(f"lstdip_account_closed_pnl{suffix}_usd{{"))
        assert float(line.split()[-1]) == pytest.approx(expected)
    assert _bot(st, ch.ts, "equity_usd") == pytest.approx(5000 + net)
    r = report(st, [5000])
    assert f"決済 1 回 {net:+.2f} ドル (負け 1 回)" in r and f"値動きを除くと {fixed:+.2f}" in r
    assert "口座の予約 1 回、購入 1 回" in r and "中央値 36 秒" in r
    assert f"値動き・両替込み {net:+.1f}" in msgs[-1]


def test_account_records_trade_time_quotes_without_changing_cash_flow(world, monkeypatch):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    # 口座の通常のドル価格は 3000 のまま。検算には売買時の 2 つの価格を使う。
    price = 2700.0

    def quote(at):
        # 最新値は売買より未来。ブロックを指定して取り直すまで使えない。
        if at is None:
            return ch.ts + 12, {"ETH": 9000}
        return at, {"ETH": price}

    monkeypatch.setattr(w, "_quote_usd", quote)
    step(ch, w, 24, 0.96)
    price = 3600.0
    step(ch, w, 12, 1.0)
    step(ch, w, 24, 1.0)
    (t,) = _mine(st)
    assert t["fx_open_ts"] == t["open_ts"] and t["fx_close_ts"] == t["close_ts"]
    assert (t["fx_open_usd"], t["fx_close_usd"]) == (2700, 3600)
    assert t["usd"] == t["usd_now"] == 3000
    assert _bot(st, ch.ts, "equity_usd") == pytest.approx(5000 / 0.96 - 5 - 4 * GAS)
    mark = t["sold"] * 3600 - t["paid"] * 2700 - 5 - 2 * (0.9 + 1.2) * GAS
    text = metrics(st, {"ethereum": ch.ts}, now=ch.ts)
    line = next(line for line in text.splitlines() if line.startswith("lstdip_account_closed_pnl_at_trade_usd{"))
    assert float(line.split()[-1]) == pytest.approx(mark)
    assert f"売買時のドル価格で再評価すると {mark:+.2f}" in report(st, [5000])


def test_missing_trade_quote_does_not_erase_a_fill_or_count_as_zero(world, monkeypatch):
    ch, st, w = world
    step(ch, w, 12, 0.96)

    def unavailable(at):
        raise RpcError("down")

    with monkeypatch.context() as m:
        m.setattr(w, "_quote_usd", unavailable)
        step(ch, w, 24, 0.96)
    step(ch, w, 12, 1.0)
    step(ch, w, 24, 1.0)
    (t,) = _mine(st)
    assert t["close_ts"] and t["fx_open_usd"] is None and t["fx_close_usd"] == 3000
    assert _bot(st, ch.ts, "equity_usd") > 5000
    text = metrics(st, {"ethereum": ch.ts}, now=ch.ts)
    assert "lstdip_account_closed_pnl_at_trade_usd{" not in text and "lstdip_account_closed_pnl_usd{" in text
    assert "価格欠損のため不明" in report(st, [5000])


def test_account_missed_order_does_not_become_another_pool(world):
    ch, st, w = world
    _both(ch, w, 12, 0.95, 0.96)
    _both(ch, w, 24, 1.0, 0.96)  # 注文した ROUTE は戻ってしまい、買えなかった
    assert len(st.rows("SELECT * FROM trades")) == 1 and not _mine(st)
    assert w.account.order is None


def test_account_cannot_spend_money_it_gets_later(world):
    ch, st, w = world
    _both(ch, w, 12, 0.96, 1.0)
    _both(ch, w, 24, 0.96, 1.0)
    ch.sell = {ROUTE.pool: 1.0, OTHER.pool: 1.0}
    _both(ch, w, 12, 0.96, 0.95)  # 保有中に OTHER の合図
    _both(ch, w, 24, 0.96, 0.95)  # 売れたのと同じ回に、見張りは OTHER を買う
    assert st.rows("SELECT close_ts FROM trades")[0]["close_ts"] and len(st.rows("SELECT * FROM trades")) == 2
    assert [x["route"] for x in _mine(st)] == [ROUTE.key]


def test_account_pays_only_eth_or_wbtc():
    ch, st = FakeChain(), Store(":memory:")
    a = Account(st, ch.name, 5000)
    a.observe(D0, {"ETH": 3000.0})
    sig = lambda i, d, **kw: Sig(i, dataclasses.replace(ROUTE, **kw), 5000, 1, 1, 1, d)  # noqa: E731
    got = a.candidates([sig(1, 0.05, quote="rETH"), sig(2, 0.019), sig(3, 0.03), sig(4, 0.04)])
    assert [x.id for x in got] == [4, 3]


def test_account_does_not_order_a_pool_it_could_not_buy():
    ch, st = FakeChain(), Store(":memory:")
    thin = dataclasses.replace(ROUTE, asset_addr="0x" + "99" * 20)  # 売り先が自分のプールだけの別の組
    w = Watcher(ch, ch, [thin, OTHER], st, [5000], 400_000, 1.0, say=lambda m: None)
    w.backfill()
    w._check = (lambda real: lambda r, *a: ("thin", None, 1.0, 1.0) if r.key == thin.key else real(r, *a))(w._check)
    _both(ch, w, 12, 0.90, 0.96)  # 一番安いのは、出口が薄くて買えない
    _both(ch, w, 24, 0.90, 0.96)
    assert [x["route"] for x in _mine(st)] == [OTHER.key]


def test_account_check_failure_does_not_stop_the_watch(world):
    ch, st, w = world
    real, w._check = w._check, lambda *a: (_ for _ in ()).throw(RpcError("down"))
    step(ch, w, 12, 0.96)
    w._check = real
    step(ch, w, 24, 0.96)
    assert len(st.rows("SELECT * FROM trades")) == 1 and not _mine(st)


def test_stale_dollar_at_fill_cancels_only_the_paper_order(world, monkeypatch):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    assert w.account.order
    w.usd_at -= 901
    monkeypatch.setattr(w, "_update_usd", lambda block: (_ for _ in ()).throw(RpcError("down")))
    step(ch, w, 24, 0.96)
    assert not _mine(st) and w.account.order is None
    (sig,) = st.rows("SELECT * FROM signals")
    assert sig["result"] == "open" and sig["account_result"] == "stale_usd"
    assert len(st.rows("SELECT * FROM trades")) == 1


def test_restart_marks_pending_account_order_lost(world):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    assert w.account.order
    w = Watcher(ch, ch, [ROUTE, OTHER], st, [5000], 400_000, 1.0, say=lambda m: None)
    step(ch, w, 24, 1.0)
    (sig,) = st.rows("SELECT * FROM signals")
    assert sig["account_result"] == sig["result"] == "lost"
    assert not _mine(st) and "停止で不明 1 件" in report(st, [5000])


def test_account_waits_for_a_fresh_dollar_price(world):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    step(ch, w, 24, 0.96)
    step(ch, w, 12, 1.0)
    assert _bot(st, D0, "equity_usd") > 5000

    def down(block):
        raise RpcError("down")

    good = w._update_usd
    w._update_usd = down
    w.usd_at -= 1000
    step(ch, w, 12, 1.0)
    assert _bot(st, D0, "equity_usd") is None and not w.usd_fresh()
    step(ch, w, 24, 1.0)
    (t,) = _mine(st)
    assert t["close_ts"] and _bot(st, D0, "equity_usd") is None  # 売れたが、いくらになったかはまだ分からない
    assert "ドル換算待ち 1 件" in report(st, [5000])
    assert "lstdip_account_closed_pnl_usd{" not in metrics(st, {"ethereum": ch.ts}, now=ch.ts)
    step(ch, w, 12, 0.96)
    assert w.account.order is None  # 新しくは買わない
    w._update_usd, w.usd, w.usd_at = good, {"ETH": 1500.0, "BTC": 1.0}, time.time()
    step(ch, w, 12, 1.0)
    assert _bot(st, D0, "equity_usd") == pytest.approx(2500 / 0.96 - 5 - 4 * GAS)


def test_account_restarts_when_the_size_changes(world):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    step(ch, w, 24, 0.96)
    w = Watcher(ch, ch, [ROUTE, OTHER], st, [20000], 400_000, 1.0, say=lambda m: None)
    step(ch, w, 12, 1.0)
    assert _bot(st, D0, "capital_usd") == 5000  # 持っている間は前の口座のまま
    step(ch, w, 24, 1.0)
    assert _bot(st, D0, "capital_usd") == _bot(st, D0, "equity_usd") == 20000


def test_account_row_exists_before_the_first_read():
    ch, st = FakeChain(), Store(":memory:")
    Watcher(ch, ch, [ROUTE], st, [5000], 400_000, 1.0, say=lambda m: None)
    assert _bot(st, D0, "running") is None and _bot(st, D0, "equity_usd") is None
    assert _bot(st, D0 + 301, "running") == 0  # 初期化の猶予を過ぎても読めなければ停止
    assert _bot(st, D0, "errors_1h") == 0 and "None" not in metrics(st, {"ethereum": D0}, now=D0)


def test_account_skips_signals_while_holding(world):
    ch, st, w = world
    _both(ch, w, 12, 0.96, 1.0)
    _both(ch, w, 24, 0.96, 1.0)
    ch.sell = {ROUTE.pool: 0.96, OTHER.pool: 0.96}
    _both(ch, w, 200, 0.96, 0.95)
    _both(ch, w, 24, 0.96, 0.95)
    assert len(st.rows("SELECT * FROM trades")) == 2
    assert [x["route"] for x in st.rows("SELECT * FROM trades WHERE account_cost IS NOT NULL")] == [ROUTE.key]


def test_account_follows_eth_price_and_remembers_drawdown_after_restart(world):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    step(ch, w, 24, 0.96)
    w.usd["ETH"] = 1500  # 持っている間に ETH が半分になった
    step(ch, w, 12, 0.96)
    low = _bot(st, D0, "equity_usd")
    assert low == pytest.approx(2500 - 5 - 4 * GAS) and _bot(st, D0, "drawdown_ratio") == pytest.approx(1 - low / 5000)
    w = Watcher(ch, ch, [ROUTE, OTHER], st, [5000], 400_000, 1.0, say=lambda m: None)
    step(ch, w, 12, 0.96)
    (a,) = st.rows("SELECT * FROM account")
    assert a["max_dd"] == pytest.approx(1 - low / 5000) and a["equity"] > 4900 and a["started_ts"] < a["updated_ts"]


def test_account_counts_a_dead_pool_as_loss_only_after_the_deadline(world):
    ch, st, w = world
    step(ch, w, 12, 0.96)
    step(ch, w, 24, 0.96)
    ch.sell = {ROUTE.pool: None, OTHER.pool: None}
    ch.price[OTHER.pool] = None
    step(ch, w, 12, None)
    assert _bot(st, D0, "equity_usd") is None and st.rows("SELECT max_dd FROM account")[0]["max_dd"] < 0.01
    ch.ts += int(R.max_hold_sec)
    w.backfill()
    step(ch, w, 0, None)
    assert st.rows("SELECT max_dd FROM account")[0]["max_dd"] < 0.01  # 期限の時に 1 回読めなかっただけでは決めない
    step(ch, w, 3600, None)
    assert _bot(st, ch.ts, "equity_usd", ok=ch.ts) == pytest.approx(-5 - 4 * GAS)


def test_account_stops_showing_value_when_reads_stop(world):
    ch, st, w = world
    step(ch, w, 12, 1.0)
    assert _bot(st, D0 + 300, "running") == 1 and _bot(st, D0 + 301, "running") == 0
    assert _bot(st, D0 + 301, "equity_usd") is None and _bot(st, D0, "errors_1h", {"ethereum": 3}) == 3


def test_lstdip_is_listed_once_on_the_overview():
    d = json.loads(Path("deploy/monitoring/grafana/dashboards/overview.json").read_text())
    p = {x["id"]: x for x in d["panels"]}
    assert '"page", "trade-bot-factory-lstdip", "bot", "lstdip-.+")' in p[10]["targets"][0]["expr"]
    assert all('service!~"lstdip-.+"' in t["expr"] for t in p[13]["targets"])


@pytest.mark.parametrize("offset", [-2, 3])
def test_l2_replay_refreshes_usd_and_rates_using_only_known_blocks(offset):
    class Ethereum(FakeChain):
        def block_at(self, ts, tolerance, near=None):
            return int(ts // 12) + offset

        def read(self, quotes, block=None):
            if not quotes:
                return Snapshot(block * 12, [])
            usd_blocks.append(block)
            return Snapshot(block * 12, [3000 if block * 12 < D0 + 300 else 1500, 900])

        def call_many(self, calls, block=None):
            rate_blocks.append(block)
            return super().call_many(calls, block)

    ch, eth, st = FakeChain(), Ethereum(), Store(":memory:")
    usd_blocks, rate_blocks = [], []
    ch.name = "base"
    w = Watcher(ch, eth, [dataclasses.replace(ROUTE, chain="base")], st, [5000], 400_000, 1.0, say=lambda m: None)
    w.backfill(D0)
    w.tick(D0 + 5)
    eth.rate = 1.1
    w.tick(D0 + 304)
    assert w.usd["ETH"] == 3000 and w.rates["RETH"] == 1
    w.tick(D0 + 305)
    assert w.usd["ETH"] == 1500 and w.rates["RETH"] == pytest.approx(1.1)
    assert usd_blocks == rate_blocks == [D0 // 12, (D0 + 300) // 12]


def test_replay_expires_stale_prices_using_block_time(world, monkeypatch):
    ch, st, w = world
    w.tick(D0)
    assert w.usd_fresh() and w.rates
    monkeypatch.setattr(w, "_update_usd", lambda block: (_ for _ in ()).throw(RpcError("down")))
    ch.rate = None
    w.tick(D0 + 901)
    assert not w.usd_fresh() and w.rates
    w.tick(D0 + 3601)
    assert not w.rates
