import asyncio
import base64
import hashlib
import hmac
import json
import re
from pathlib import Path

from tbf.dexspike import metrics
from tbf.dexspike import watch as w

ROOT = Path(__file__).resolve().parent.parent


def C(ts, o, h, l, c):
    return w.Candle(ts, o, h, l, c, 0.0)


class FakeHttp:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers))
        return self.replies.pop(0)


def rows(*items):
    """(ts, close, confirm) -> REST の 1 行。新しい順で返る想定で逆にして渡す"""
    out = [[str(ts), str(c), str(c), str(c), str(c), "1", "100", str(conf)] for ts, c, conf in items]
    return json.dumps({"code": "0", "msg": "", "data": out[::-1]})


def test_fetch_signs_and_sorts():
    http = FakeHttp([(200, rows((1000, 1.0, 1), (2000, 2.0, 1), (3000, 3.0, 0)))])
    got = asyncio.run(w.fetch_candles(http, ["k", "s", "p"], w.PAXG, 70, 1700000000.5))
    assert [(c.ts, ok) for c, ok in got] == [(1000, True), (2000, True), (3000, False)]
    method, url, h = http.calls[0]
    path = url.removeprefix(w.BASE_URL)
    assert method == "GET" and "bar=1s" in path and "limit=70" in path and "chainIndex=1" in path
    ts = "2023-11-14T22:13:20.500Z"
    want = base64.b64encode(hmac.new(b"s", (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
    assert h["OK-ACCESS-TIMESTAMP"] == ts and h["OK-ACCESS-SIGN"] == want and h["OK-ACCESS-KEY"] == "k"


def test_fetch_raises_on_okx_error():
    http = FakeHttp([(402, json.dumps({"code": "60036", "msg": "nope"}))])
    try:
        asyncio.run(w.fetch_candles(http, ["k", "s", "p"], w.PAXG, 70, 0))
    except w.OkxError as e:
        assert "60036" in str(e)
    else:
        raise AssertionError


def test_feed_skips_seen_and_unconfirmed_and_cuts_after_gap(tmp_path):
    r = w.Recorder(tmp_path, "x", 2.0, now=lambda: 10)
    batch = [(C(1000, 100, 100, 100, 100), True), (C(2000, 100, 100, 100, 101), True), (C(3000, 101, 101, 101, 101), False)]
    last = w.feed(r, batch, None)
    assert last == 2000 and r.n == 2 and r.last_price == 101
    # 次の回: 2000 は見た、3000 が確定
    last = w.feed(r, [(C(2000, 100, 100, 100, 101), True), (C(3000, 101, 101, 101, 101), True)], last)
    assert last == 3000 and r.n == 3 and r.prev_close == 101
    # 重ならない (取りこぼした): 前の終値からの差を 1 秒の動きにしない
    last = w.feed(r, [(C(90_000, 110, 110, 110, 110), True)], last)
    assert last == 90_000 and r.n_spikes == 0


def test_fetch_limit_covers_interval():
    assert w.fetch_limit(30) == 70 and w.fetch_limit(250) == 299 and w.fetch_limit(1) == 12


def test_spike_range_and_gap():
    m = w.spike(C(0, 100, 102, 100, 101), None)
    assert abs(m["range"] - 2.0) < 1e-9 and "up" not in m
    m = w.spike(C(0, 100, 100.5, 99.9, 100), 98.0)
    assert m["up"] > 2.0 and w.hit(m, 2.0)
    assert not w.hit(w.spike(C(0, 100, 100.5, 100, 100.2), 100.0), 2.0)


def test_recorder_writes_once_per_second_and_flags(tmp_path):
    r = w.Recorder(tmp_path, "x", 2.0, now=lambda: 3.5)
    r.push(C(1000, 100, 100, 100, 100), False)
    r.push(C(1000, 100, 100.1, 100, 100.1), True)          # 確定 -> 書く
    r.push(C(2000, 100.1, 103, 100.1, 102), False)          # 途中
    r.push(C(2000, 100.1, 103.5, 100.1, 102), False)        # 同じ秒の更新
    r.push(C(3000, 102, 102, 102, 102), False)              # 秒が変わった -> 2000 を書く
    r.flush()
    rows = [json.loads(x) for x in (tmp_path / "x_1s.jsonl").read_text().splitlines()]
    assert [x["ts"] for x in rows] == [1000, 2000, 3000]
    assert rows[1]["h"] == 103.5
    spikes = [json.loads(x) for x in (tmp_path / "x_spikes.jsonl").read_text().splitlines()]
    assert [s["ts"] for s in spikes] == [2000]
    assert r.n == 3 and r.n_spikes == 1 and r.last_price == 102


def test_recorder_keeps_spike_count_across_restart_and_can_skip_candles(tmp_path):
    r = w.Recorder(tmp_path, "x", 1.0, save_candles=False, now=lambda: 10)
    r.push(C(1000, 100, 100, 100, 100), True)
    r.push(C(2000, 100, 102, 100, 102), True)
    assert not (tmp_path / "x_1s.jsonl").exists()
    r2 = w.Recorder(tmp_path, "x", 1.0)
    assert r2.spikes_total == 1 and r2.recent[-1]["seq"] == 1


def test_window_drops_old_candles(tmp_path):
    t = [100.0]
    r = w.Recorder(tmp_path, "x", 2.0, now=lambda: t[0])
    r.push(C(50_000, 100, 101, 100, 100), True)
    r.push(C(90_000, 100, 100.2, 100, 100.1), True)
    assert len(r.windowed()) == 2
    t[0] = 140.0
    assert [c.ts for c, _ in r.windowed()] == [90_000]


def test_metrics_render(tmp_path):
    st = w.Status(w.PAXG, 2.0, configured=False)
    text = metrics.render(None, st)
    assert "dexspike_configured 0" in text and "dexspike_price" not in text

    st = w.Status(w.PAXG, 2.0, configured=True)
    st.connected = True
    r = w.Recorder(tmp_path, "x", 2.0, now=lambda: 3.0)
    r.push(C(1000, 100, 100, 100, 100), True)
    r.push(C(2000, 100, 103, 99, 101), True)
    text = metrics.render(r, st)
    assert "dexspike_connected 1" in text
    assert re.search(r'dexspike_window_move_percent\{token="[^"]+",kind="up"\} 3\.0', text)
    assert re.search(r'dexspike_window_price\{token="[^"]+",side="high"\} 103', text)
    assert re.search(r'dexspike_spike_timestamp_seconds\{[^}]*seq="1"[^}]*\} 2\.0', text)
    assert "dexspike_spikes_total" in text


def test_dashboard_and_alerts_use_existing_metrics():
    """ダッシュボードとアラートが、metrics.py の出していない名前を使っていないか"""
    d = json.loads((ROOT / "deploy/monitoring/grafana/dashboards/trade-bots-research.json").read_text())
    exprs = [t["expr"] for p in d["panels"] for t in p.get("targets", [])]
    exprs.append((ROOT / "deploy/monitoring/prometheus/alerts.yml").read_text())
    names = {n for e in exprs for n in re.findall(r"dexspike_[a-z0-9_]+", e)}
    src = (ROOT / "tbf/dexspike/metrics.py").read_text()
    assert len(names) > 5 and all(f'"{n}"' in src for n in names), names


def test_solana_token_is_accepted_and_sent_as_is():
    assert w.valid_token(w.PAXG) and w.valid_token(w.WSOL)
    assert not w.valid_token("So11111111111111111111111111111111111111112")  # チェーン番号が無い
    assert not w.valid_token("501:0x1234") and not w.valid_token("1:")
    # Solana のアドレスは大文字と小文字で別物。小文字にしない
    assert "tokenContractAddress=So11111111111111111111111111111111111111112" in w.candles_query(w.WSOL, 70)
    assert "chainIndex=501" in w.candles_query(w.WSOL, 70)
    # 0x... はこれまでどおり小文字にそろえる
    assert "0xabcdef" in w.candles_query("1:0xABCDEF" + "0" * 34, 70)
