"""
gap-paradex の数字を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。127.0.0.1 でだけ待ち受ける。
価格差 bot の paper 口座・入口指値の距離は 3 市場共通の形式でも出す。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from tbf.pdxgap.feeds import STALE_SEC
from tbf.promtext import Lines, price_text

if TYPE_CHECKING:
    from tbf.pdxgap.feeds import FeedStatus
    from tbf.pdxgap.strategy import Engine


def render(eng: Engine, feeds: list[FeedStatus], now: Callable[[], float] = time.time) -> str:
    out = Lines()
    stamp = now()
    m = out.metric
    mode = {"mode": eng.cfg.mode, "broker": eng.broker.name}
    m("pdxgap_up", "pdxgap が動いている", "gauge", [(mode, 1)])
    m("pdxgap_scrape_timestamp_seconds", "この数字を作った時刻", "gauge", [({}, round(stamp, 3))])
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
    nowms = int(stamp * 1000)
    for mk, ep in eng.episodes.items():
        lab = {"market": mk}
        pos.append(({**lab, "venue": "paradex"}, ep.pdx_pos))
        pos.append(({**lab, "venue": eng.cfg.hedge}, ep.bn_pos))
        u = eng.account_mark(ep, nowms)
        if u is not None:
            upnl.append((lab, round(u, 6)))
        age.append((lab, round((nowms - ep.t1) / 1000, 1)))
        for f in ep.flags:
            flagged.append(({**lab, "flag": f}, 1))
    m("pdxgap_position", "持ち高 (枚、買いが正。ヘッジ側はヘッジ先の枚)", "gauge", pos)
    m("pdxgap_unrealized_pnl_usd", "閉じていない取得を、いまの値段で両方閉じたとしたら (手数料と滑りは入れない)", "gauge", upnl)
    m("pdxgap_episode_age_seconds", "最初の約定からの経過", "gauge", age)
    m("pdxgap_episode_flag", "閉じていない取得に付いた印 (max_hold = 持ちすぎ、hedge_over_display など)", "gauge", flagged)
    t_ms = int(nowms)
    gaps, ext = [], []
    for mk in sorted(eng.markets):
        for kind, v in eng.market_gaps(mk, t_ms).items():
            gaps.append(({"market": mk, "kind": kind}, round(v, 2)))
        for kind, v in eng.gap_extremes(mk, t_ms).items():
            ext.append(({"market": mk, "dir": kind}, round(v, 2)))
    m("pdxgap_market_gap_bps", "Paradex の最良買い (best_bid)・最良売り (best_ask)・最後の通常約定 (last_trade。1 分以内) の、"
      "Hyperliquid の板の仲値 (Paradex の単位) からの乖離 (bps。プラスは Paradex が上)", "gauge", gaps)
    m("pdxgap_market_gap_max_bps", "直近 1 分の最大の乖離 (bps)。up = 最良買いか約定が Hyperliquid より上 (売りの指値の側)、"
      "down = 最良売りか約定が下 (買いの指値の側、負の値)", "gauge", ext)
    distances = eng.order_distances(t_ms)
    m("pdxgap_order_distance_bps", "置いている入口の指値まで、あとどれだけ動けば届くか (bps。買いは最良買いから、売りは最良売りから)", "gauge",
      [({"market": mk, "side": side}, round(v, 2)) for mk, side, v in distances])
    m("pdxgap_gaps_total", "Paradex の約定のチャンネルが切れていた区間の数 (再起動しても続く)", "counter", [({}, t.gaps)])
    m("pdxgap_excluded_episodes_total", "ヘッジの値段が分からず損益の通算から外した取得 (再起動しても続く)", "counter", [({}, t.excluded_unknown)])
    if eng.account:
        priced = all(eng.left_out(ep) or eng.account_mark(ep, nowms) is not None for ep in eng.episodes.values())
        _paper_bot(out, eng, feeds, nowms, priced, distances)
    if eng.bot == "gap-paradex":
        return out.text()
    # Paradex 以外の取引所 (tbf/dexgap)。数字の名前の頭は dexgap_ にそろえ、どの bot かはラベル (bot と、Prometheus が付ける job) で分ける
    label = {"mode": eng.cfg.mode, "bot": eng.bot, "gap_bp": f"{eng.cfg.gap_pct * 1e4:g}"}
    m("pdxgap_realized_usdt", "Realized paper PnL", "gauge", [(label, t.pnl)])
    m("pdxgap_closed", "Closed episodes including exclusions", "gauge", [(label, t.episodes)])
    m("pdxgap_excluded", "Closed episodes excluded from PnL", "gauge", [(label, t.excluded_unknown)])
    if eng.cfg.hl_dexes:
        for name, text, all_, other in (("realized_usdt", "Realized paper PnL by class", t.pnl, t.other_pnl),
                                        ("closed", "Closed episodes by class", t.episodes, t.other_episodes),
                                        ("excluded", "Excluded episodes by class", t.excluded_unknown, t.other_excluded)):
            m(f"pdxgap_class_{name}", text, "gauge",
              [({"mode": eng.cfg.mode, "bot": eng.bot, "class": c}, v) for c, v in (("コイン", all_ - other), ("株・商品など", other))])
    mirrors = getattr(eng, "mirrors", [])
    if mirrors:
        every = sorted((eng, *mirrors), key=lambda e: e.variant)
        for name, text, value in (("realized_usdt", "Realized paper PnL by requote method", lambda x: x.totals.pnl),
                                  ("closed", "Closed episodes by requote method", lambda x: x.totals.episodes),
                                  ("excluded", "Excluded episodes by requote method", lambda x: x.totals.excluded_unknown),
                                  ("open", "Open episodes by requote method", lambda x: len(x.episodes)),
                                  ("orders_total", "Orders placed or moved by requote method since start", lambda x: x.broker.counters.get("orders_placed"))):
            m(f"pdxgap_variant_{name}", text, "gauge", [({"mode": eng.cfg.mode, "bot": eng.bot, "variant": e.variant}, value(e)) for e in every])
    if getattr(eng, "usual", None) is not None:
        m("pdxgap_usual_gap_bps", "ふだんのずれ (bps。プラスは Paradex がいつも上)。指値の基準に足している", "gauge",
          [({"market": mk}, round(g * 1e4, 2)) for mk in sorted(eng.markets) if (g := eng.usual_gap(mk)) is not None])
    lead = getattr(eng, "lead_status", None)
    if lead is not None:
        m("pdxgap_lead_connected", "1 なら先読みの Binance を受けている (0 でも Hyperliquid だけで動く)", "gauge", [({}, 1 if lead.connected else 0)])
        m("pdxgap_lead_markets", "先読みの Binance に対応がある銘柄の数", "gauge", [({}, eng.fast.bn_markets)])
    text = re.sub(r"^(# (?:HELP|TYPE) )?pdxgap_", r"\g<1>dexgap_", out.text(), flags=re.M)
    return text.replace("Paradex", eng.maker_label).replace("pdxgap", eng.bot)


def _market_rows(eng: Engine) -> list[tuple[dict, float]]:
    states: dict[str, int] = {}
    for mk in eng.markets:
        s = eng.tradable(mk) or "tradable"
        states[s] = states.get(s, 0) + 1
    return [({"state": k}, v) for k, v in sorted(states.items())]


def _paper_bot(
    out: Lines, eng: Engine, feeds: list[FeedStatus], now: int, priced: bool, distances: list[tuple[str, str, float]],
) -> None:
    """Bot 一覧と個別ページで共通の paper 口座。持ち高の数は両脚で 1 銘柄。"""
    connected = bool(feeds) and all(f.connected and 0 <= now / 1000 - f.last_msg <= STALE_SEC for f in feeds)
    errors = sum(f.decode_errors for f in feeds) + eng.counters.get("rest_errors") + eng.counters.get("hedge_failed")
    ready = {
        mk for mk, info in eng.markets.items()
        if eng.tradable(mk) is None and eng.md.ref_price(info, now, eng.cfg.max_ref_age_sec * 1000) is not None
    }
    valid = paper_bot_metrics(
        out, eng, now, bot=eng.bot, venue=eng.maker_label, connected=connected, priced=priced, errors=errors,
        ready=ready, distances=distances,
    )
    labels = {"mode": "paper", "bot": eng.bot}
    out.metric("pdxgap_max_drawdown_ratio", "Maximum drawdown", "gauge", [(labels, eng.account.max_dd)])
    out.metric("pdxgap_equity_available", "All positions priced", "gauge", [(labels, int(valid))])
    if valid:
        out.metric("pdxgap_open_pnl_usd", "Open PnL", "gauge", [(labels, eng.account.unrealized)])


def paper_bot_metrics(
    out: Lines, eng: Engine, now: int, *, bot: str, venue: str, connected: bool, priced: bool, errors: int,
    ready: set[str], distances: list[tuple[str, str, float]],
) -> bool:
    """共通の口座を 1 bot につき 1 回出し、評価額の有無を返す。"""
    account = eng.account
    assert account is not None and eng.cfg.mode == "paper"
    labels = {"mode": "paper", "bot": bot}

    def gauge(name: str, value: float) -> None:
        out.metric(name, name, "gauge", [(labels, value)])

    fresh = 0 <= now - account.updated_ms <= 2 * eng.grid_ms
    gauge("tbf_bot_errors_1h", account.errors_1h(now, errors))
    gauge("tbf_bot_running", int(connected and fresh))
    gauge("tbf_bot_updated_timestamp_seconds", account.updated_ms / 1000)
    gauge("tbf_bot_capital_usd", account.capital)
    gauge("tbf_bot_peak_equity_usd", account.peak)
    description = f"{venue} に ±{eng.cfg.gap_pct * 100:g}% の指値、{eng.cfg.hedge_label} でヘッジ（片側 {eng.cfg.order_usd:,.0f} USD）"
    out.metric("tbf_bot_info", "Strategy description", "gauge", [({**labels, "description": description}, 1)])
    positions = []
    for market, ep in eng.episodes.items():
        if ep.pdx_pos:
            positions.append(({**labels, "instrument": market}, ep.pdx_pos))
        elif ep.bn_pos:
            positions.append(({**labels, "instrument": eng.markets[market].bn}, ep.bn_pos))
    out.metric("tbf_bot_position_qty", "Position size", "gauge", positions)

    # 一部だけの損益を合計すると、見かけの利益やドローダウンになる。
    valid = fresh and priced and account.equity is not None
    if valid:
        gauge("tbf_bot_equity_usd", account.equity)
        gauge("tbf_bot_return_ratio", account.equity / account.capital - 1)
        gauge("tbf_bot_drawdown_ratio", 1 - account.equity / account.peak)

    # 乖離率の比較用の口座には PaperAccount を付けない。ここには各市場の主口座だけが来る。
    gauge("gap_paper_max_drawdown_ratio", account.max_dd)
    gauge("gap_paper_equity_available", int(valid))
    gauge("gap_paper_ready_markets", len(ready))
    gauge("gap_paper_orders", len(eng.broker.open_orders()))
    gauge("gap_paper_positions", len(eng.episodes))
    gauge("gap_paper_left_out", sum(eng.left_out(ep) for ep in eng.episodes.values()))
    gauge("gap_paper_closed", eng.totals.episodes)
    gauge("gap_paper_excluded", eng.totals.excluded_unknown)
    gauge("gap_paper_realized_usd", eng.totals.pnl)
    if valid:
        gauge("gap_paper_open_pnl_usd", account.unrealized)
    legs = [
        ({**labels, "market": mk, "venue": venue, **({"leg": leg} if eng.cfg.hedge != "binance" else {})}, qty)
        for mk, ep in eng.episodes.items()
        for leg, venue, qty in (("entry", eng.maker_venue, ep.pdx_pos), ("hedge", eng.cfg.hedge, ep.bn_pos))
    ]
    out.metric("gap_paper_position_qty", "Positions by leg", "gauge", legs)

    # 表と銘柄選択で同じ略称を使う。k や 1000 などの単位を表す接頭辞は残す。
    suffix = "-USD-PERP" if eng.maker_venue == "paradex" else "USDT"
    entries = [
        ({**labels, "symbol": mk.removesuffix(suffix), "side": side}, round(bps, 2))
        for mk, side, bps in distances if mk in ready
    ]
    out.metric("gap_paper_order_distance_bps", "Distance from same-side quote to entry order (bps)", "gauge", entries)
    _position_rows(out, eng, labels, now)
    return valid


def _position_rows(out: Lines, eng: Engine, labels: dict, now: int) -> None:
    """ポジションごとの含み損益と、終わったポジション。名前と項目は worker の bot (tbf/worker/ops.py) と同じ。
    値段は指値を置いた側のもの。損益は両脚の合計で、手数料と資金調達を含む"""
    opened, marks, unrealized, gaps = [], [], [], []
    for market, ep in eng.episodes.items():
        lab = {**labels, "instrument": market}
        entry = ep.entry_usd / ep.entry_qty if ep.entry_qty else ep.entry_px
        opened.append(({**lab, "side": "long" if ep.side > 0 else "short", "entry": price_text(entry)}, ep.t1 / 1000))
        gaps += [({**labels, "market": market, "basis": k}, round(v, 6)) for k, v in eng.remaining_gap(ep, now).items()]
        try:
            value = None if market in eng.gone else eng.unrealized(ep)  # 上場廃止の銘柄は、残っている値段も古い
        except (KeyError, TypeError, ValueError, AttributeError):  # 壊れた気配 (account.open_pnl と同じ)
            value = None
        if value is not None:
            marks.append((lab, eng.md.marks[market]))
            unrealized.append((lab, round(value, 6)))
    out.metric("tbf_bot_position_opened_timestamp_seconds", "When the open position was entered", "gauge", opened)
    out.metric("tbf_bot_position_price", "Maker venue mark price of the open position", "gauge", marks)
    out.metric("tbf_bot_position_unrealized_usd", "Open PnL of both legs including booked fees and funding", "gauge", unrealized)
    out.metric("gap_paper_remaining_gap_ratio", "Gap to the hedge venue left before the open position can be closed (0 = closed up)", "gauge", gaps)
    closed = []
    for r in eng.history:
        # 出口の約定は、建てた側と逆の、指値を置いた側の約定
        exits = [f for f in r["fills"] if f["venue"] == eng.maker_venue and f["side"] != r["side"]]
        qty = sum(f["qty"] for f in exits)
        closed.append(({
            **labels, "id": r["id"], "instrument": r["market"], "side": "long" if r["side"] == "BUY" else "short",
            "opened_ms": r["t1"], "entry": price_text(r["entry_usd"] / r["entry_qty"] if r["entry_qty"] else r["entry_px"]),
            "exit": price_text(sum(f["qty"] * f["px"] for f in exits) / qty) if qty else "", "qty": f"{r['entry_qty']:.10g}",
            "pnl": f"{r['pnl']:.10g}", "ret": f"{r['pnl'] / r['entry_usd']:.10g}" if r["entry_usd"] else "",
            "excluded": "yes" if r["pnl_excluded"] else "no",
        }, r["closed_at"] / 1000))
    out.metric("tbf_trade_closed_timestamp_seconds", "Recent closed positions (one series per round trip)", "gauge", closed)
