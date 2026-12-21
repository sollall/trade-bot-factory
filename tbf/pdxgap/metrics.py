"""
pdxgap の数字を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。127.0.0.1 でだけ待ち受ける。
銘柄ごとの数字は、持ち高のある銘柄だけ出す (70 銘柄 × 全部だと多すぎるので)
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable

from tbf.promtext import Lines

if TYPE_CHECKING:
    from tbf.pdxgap.feeds import FeedStatus
    from tbf.pdxgap.strategy import Engine


def render(eng: "Engine", feeds: list["FeedStatus"], now: Callable[[], float] = time.time) -> str:
    out = Lines()
    m = out.metric
    mode = {"mode": eng.cfg.mode, "broker": eng.broker.name}
    m("pdxgap_up", "pdxgap が動いている", "gauge", [(mode, 1)])
    m("pdxgap_scrape_timestamp_seconds", "この数字を作った時刻", "gauge", [({}, round(now(), 3))])
    m("pdxgap_markets", "対象の銘柄 (state = tradable は入口を置ける、それ以外は置けない理由)", "gauge", _market_rows(eng))
    m("pdxgap_feed_connected", "1 ならつながっていて購読も終わっている", "gauge", [({"feed": f.name}, 1 if f.connected else 0) for f in feeds])
    m("pdxgap_feed_last_message_timestamp_seconds", "最後に受け取った時刻", "gauge",
      [({"feed": f.name}, round(f.last_msg, 3)) for f in feeds if f.last_msg])
    m("pdxgap_feed_reconnects_total", "つなぎ直した回数 (起動してから)", "counter", [({"feed": f.name}, f.reconnects) for f in feeds])
    m("pdxgap_feed_decode_errors_total", "解読できなかったフレーム (起動してから)", "counter", [({"feed": f.name}, f.decode_errors) for f in feeds])
    counts = {**{f"engine_{k}": v for k, v in eng.counters.c.items()}, **{f"broker_{k}": v for k, v in eng.broker.counters.c.items()}}
    m("pdxgap_events_total", "数えているできごと (起動してから)。約定・ヘッジ・post-only の拒否・板の連番の欠けなど", "counter",
      [({"event": k}, v) for k, v in sorted(counts.items())])
    m("pdxgap_open_orders", "いま置いている指値 (paper は仮想)", "gauge", [({}, len(eng.broker.open_orders()))])
    t = eng.totals
    m("pdxgap_episodes_closed_total", "閉じ終わった取得の数 (再起動しても続く)", "counter", [({}, t.episodes)])
    m("pdxgap_realized_pnl_usd", "閉じ終わった取得の損益の通算 (手数料・資金調達込み。再起動しても続く)", "gauge", [({}, round(t.pnl, 6))])
    m("pdxgap_open_episodes", "閉じていない取得の数", "gauge", [({}, len(eng.episodes))])
    m("pdxgap_open_usd", "閉じていない Paradex の持ち高の額の合計", "gauge", [({}, round(eng.open_usd(), 4))])
    pos, upnl, age, flagged = [], [], [], []
    nowms = now() * 1000
    for mk, ep in eng.episodes.items():
        lab = {"market": mk}
        pos.append(({**lab, "venue": "paradex"}, ep.pdx_pos))
        pos.append(({**lab, "venue": "binance"}, ep.bn_pos))
        u = eng.unrealized(ep)
        if u is not None:
            upnl.append((lab, round(u, 6)))
        age.append((lab, round((nowms - ep.t1) / 1000, 1)))
        for f in ep.flags:
            flagged.append(({**lab, "flag": f}, 1))
    m("pdxgap_position", "持ち高 (枚、買いが正。Binance は Binance の枚)", "gauge", pos)
    m("pdxgap_unrealized_pnl_usd", "閉じていない取得を、いまの値段で両方閉じたとしたら (手数料と滑りは入れない)", "gauge", upnl)
    m("pdxgap_episode_age_seconds", "最初の約定からの経過", "gauge", age)
    m("pdxgap_episode_flag", "閉じていない取得に付いた印 (max_hold = 持ちすぎ、hedge_over_display など)", "gauge", flagged)
    return out.text()


def _market_rows(eng: "Engine") -> list[tuple[dict, float]]:
    states: dict[str, int] = {}
    for mk in eng.markets:
        s = eng.tradable(mk) or "tradable"
        states[s] = states.get(s, 0) + 1
    return [({"state": k}, v) for k, v in sorted(states.items())]
