"""monpump だけの数字 (監視対象・保有の明細)。Grafana の monpump のページが使う。"""

from .strategy import WINDOW, equity

POSITION = {
    "qty": ("数量 (枚)", lambda p: p["qty"]),
    "entry_price": ("建値", lambda p: p["entry"]),
    "mark_price": ("評価に使っている直近の値", lambda p: p["mark"]),
    "stop_price": ("いまの逆指値", lambda p: p["stop"]),
    "peak_price": ("建ててからの最高値", lambda p: p["peak"]),
    "margin_usd": ("証拠金", lambda p: p["margin"]),
    "notional_usd": ("直近の値での大きさ", lambda p: p["qty"] * p["mark"]),
    "unrealized_pnl_usd": ("含み損益 (決済の費用を引く前)", lambda p: p["qty"] * (p["mark"] - p["entry"])),
    "funding_usd": ("受け取った資金調達 (払いは負)", lambda p: p["funding"]),
    "opened_time_seconds": ("建てた時刻", lambda p: p["opened"] / 1000),
}


def detail(out, book, now):
    """保存済みの口座 book を out (tbf.promtext.Lines) に足す。now はミリ秒"""

    def gauge(name, text, rows):
        out.metric("monpump_" + name, text, "gauge", rows)

    poll = book.get("poll", {})
    if poll.get("time"):
        gauge("poll_age_seconds", "最後に記録してからの秒数", [({}, (now - poll["time"]) / 1000)])
    errors = poll.get("errors", [])
    gauge("errors", "直近の巡回で失敗した取得の数", [({}, len(errors))])
    gauge("error", "直近の巡回で失敗した取得", [({"kind": e}, 1) for e in errors])

    waiting, tags = poll.get("waiting", []), poll.get("tags", {})
    gauge("waiting", "初回の急騰を待っている銘柄の数", [({}, len(waiting))])
    # タグの日時を持たない古い記録でも、銘柄名だけは出す
    gauge("watch", "監視中の銘柄", [({"symbol": s}, 1) for s in waiting])
    dated = [s for s in waiting if s in tags]
    gauge("watch_tag_time_seconds", "Monitoring Tag の告知時刻", [({"symbol": s}, tags[s] / 1000) for s in dated])
    gauge("watch_until_seconds", "監視を終える時刻", [({"symbol": s}, (tags[s] + WINDOW) / 1000) for s in dated])

    gauge("balance_usd", "残高 (確定分)", [({}, book["balance"])])
    gauge("pnl_usd", "評価額 − 初期資金", [({}, equity(book) - book["capital"])])
    gauge("max_drawdown_ratio", "動いている間に見えた最大の下落 (負の比率)", [({}, book["max_dd"])])
    closed = [r["pnl"] for r in book["history"] if "pnl" in r]
    gauge("closed_trades", "決済した回数", [({}, len(closed))])
    gauge("winning_trades", "利益で終えた回数", [({}, sum(p > 0 for p in closed))])
    gauge("realized_pnl_usd", "決済した損益の合計", [({}, sum(closed))])

    positions = sorted(book["positions"].items())
    gauge("positions", "保有中の数", [({}, len(positions))])
    for name, (text, pick) in POSITION.items():
        gauge("position_" + name, text, [({"symbol": s}, pick(p)) for s, p in positions])
