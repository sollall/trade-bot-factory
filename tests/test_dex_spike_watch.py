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
    d = json.loads((ROOT / "deploy/monitoring/grafana/dashboards/trade-bots.json").read_text())
    exprs = [t["expr"] for p in d["panels"] for t in p.get("targets", [])]
    exprs.append((ROOT / "deploy/monitoring/prometheus/alerts.yml").read_text())
    names = {n for e in exprs for n in re.findall(r"dexspike_[a-z0-9_]+", e)}
    src = (ROOT / "tbf/dexspike/metrics.py").read_text()
    assert len(names) > 5 and all(f'"{n}"' in src for n in names), names
