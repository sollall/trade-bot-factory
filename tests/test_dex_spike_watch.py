import base64
import hashlib
import hmac
import importlib.util
import json
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("dex_spike_watch", Path(__file__).parent.parent / "scripts" / "dex_spike_watch.py")
w = importlib.util.module_from_spec(_spec)
sys.modules["dex_spike_watch"] = w
_spec.loader.exec_module(w)


def C(ts, o, h, l, c):
    return w.Candle(ts, o, h, l, c, 0.0)


def test_login_sign():
    m = w.login_message("k", "s", "p", 1700000000.9)
    a = m["args"][0]
    want = base64.b64encode(hmac.new(b"s", b"1700000000GET/users/self/verify", hashlib.sha256).digest()).decode()
    assert m["op"] == "login" and a["timestamp"] == "1700000000" and a["sign"] == want and a["apiKey"] == "k"


def test_spike_range_and_gap():
    m = w.spike(C(0, 100, 102, 100, 101), None)
    assert abs(m["range"] - 2.0) < 1e-9 and "up" not in m
    m = w.spike(C(0, 100, 100.5, 99.9, 100), 98.0)
    assert m["up"] > 2.0 and w.hit(m, 2.0)
    assert not w.hit(w.spike(C(0, 100, 100.5, 100, 100.2), 100.0), 2.0)


def test_recorder_writes_once_per_second_and_flags(tmp_path):
    r = w.Recorder(tmp_path, "x", 2.0)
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
    assert r.n == 3 and r.n_spikes == 1
