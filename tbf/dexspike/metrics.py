"""
dexspike の数字を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。127.0.0.1 でだけ待ち受ける。
Prometheus は 1 分に 1 回しか集めないので、1 秒のヒゲは「直近 60 秒の中の最大」と「拾った瞬間の一覧」で出す
"""

from __future__ import annotations

import time
from typing import Callable

from tbf.dexspike.watch import RECENT_SPIKES, WINDOW_SEC, Recorder, Status, biggest
from tbf.promtext import Lines, serve  # noqa: F401  (__main__ がここから使う)


def render(rec: Recorder | None, st: Status, now: Callable[[], float] = time.time) -> str:
    out = Lines()
    t = {"token": st.token}
    out.metric("dexspike_up", "dexspike が動いている", "gauge", [({}, 1)])
    out.metric("dexspike_configured", "1 なら API キーがある。0 は鍵待ち (何もしていない)", "gauge", [({}, 1 if st.configured else 0)])
    out.metric("dexspike_connected", "1 なら最後に取りに行ったとき 1 秒足が取れた", "gauge", [({}, 1 if st.connected else 0)])
    out.metric("dexspike_threshold_percent", "拾う動きの大きさ (%)", "gauge", [(t, st.threshold)])
    out.metric("dexspike_reconnects_total", "起動してから取れなかった回数", "counter", [({}, st.reconnects)])
    if rec is None:
        return out.text()
    out.metric("dexspike_candles_total", "起動してから受けた 1 秒足の本数 (確定したもの)", "counter", [(t, rec.n)])
    out.metric("dexspike_spikes_total", "拾った回数 (再起動しても続く)", "counter", [(t, rec.spikes_total)])
    if rec.last_price is not None:
        out.metric("dexspike_price", "最後の 1 秒足の終値 (USD)", "gauge", [(t, rec.last_price)])
    if rec.last_candle_at is not None:
        out.metric("dexspike_last_candle_timestamp_seconds", "最後に確定した 1 秒足を受けた時刻", "gauge", [(t, round(rec.last_candle_at, 3))])
    win = rec.windowed()
    if win:
        hi = max(c.h for c, _ in win)
        lo = min(c.l for c, _ in win)
        out.metric(
            "dexspike_window_price", f"直近 {WINDOW_SEC} 秒の 1 秒足の高値・安値 (USD)", "gauge",
            [({**t, "side": "high"}, hi), ({**t, "side": "low"}, lo)],
        )
        out.metric(
            "dexspike_window_move_percent",
            f"直近 {WINDOW_SEC} 秒で、1 秒の間に動いた最大 (%)。kind: max = 一番大きい動き、up = 前の終値から上、down = 前の終値から下 (負)",
            "gauge",
            [
                ({**t, "kind": "max"}, round(max(biggest(m) for _, m in win), 6)),
                ({**t, "kind": "up"}, round(max(m.get("up", 0) for _, m in win), 6)),
                ({**t, "kind": "down"}, round(min(m.get("down", 0) for _, m in win), 6)),
            ],
        )
    rows = []
    for s in rec.recent:
        labels = {**t, "seq": s["seq"]}
        labels.update({k: f"{s[k]:.8g}" for k in ("o", "h", "l", "c", "range", "up", "down") if s.get(k) is not None})
        labels["vol_usd"] = f"{s.get('volUsd', 0):.0f}"
        rows.append((labels, s["ts"] / 1000))
    out.metric(
        "dexspike_spike_timestamp_seconds",
        f"拾った瞬間 1 件ごと (新しい方から {RECENT_SPIKES} 件)。値は 1 秒足の始まりの時刻、ラベルに値段と動き (%)",
        "gauge", rows,
    )
    return out.text()
