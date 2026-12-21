"""monpump の paper 口座を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。

数字は保存済みの状態ファイル (paper.json) から作る。本体のループとは別のスレッドで答えるので、
書き換え中の dict には触らず、毎回ファイルを読み直す (保存は置き換えなので、途中の中身は見えない)。
"""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tbf.promtext import Lines

logger = logging.getLogger(__name__)
RECENT = 20  # 決済の表に出す件数
CLOSES = ("stop", "delist")


def render(book):
    out = Lines()
    poll = book.get("poll", {})
    m = book.get("metrics", {})

    def gauge(name, help_, value):
        out.metric(name, help_, "gauge", [({}, float(value))])

    gauge(
        "monpump_poll_timestamp_seconds",
        "最後に一巡を記録した時刻",
        poll.get("time", 0) / 1000,
    )
    out.metric(
        "monpump_poll_error",
        "最後の一巡で取得に失敗したもの (1 が出ていれば失敗あり)",
        "gauge",
        [({"source": e}, 1) for e in poll.get("errors", [])],
    )
    gauge(
        "monpump_poll_errors",
        "最後の一巡で取得に失敗した数",
        len(poll.get("errors", [])),
    )
    gauge("monpump_capital_usdt", "初期資金", book.get("capital", 0))
    gauge(
        "monpump_balance_usdt",
        "残高 (確定した損益と資金調達料を含む)",
        book.get("balance", 0),
    )
    gauge("monpump_equity_usdt", "評価額 (含み損益を含む)", m.get("equity", 0))
    gauge("monpump_pnl_usdt", "評価額 - 初期資金", m.get("pnl", 0))
    gauge(
        "monpump_drawdown_ratio", "いまのドローダウン (負の小数)", m.get("drawdown", 0)
    )
    gauge(
        "monpump_max_drawdown_ratio",
        "稼働中に観測した最大ドローダウン (負の小数)",
        m.get("max_drawdown", 0),
    )

    deadlines = poll.get("deadlines", {})
    waiting = poll.get("waiting", [])
    gauge("monpump_watching", "初回の急騰を待っている銘柄の数", len(waiting))
    out.metric(
        "monpump_watch_deadline_timestamp_seconds",
        "監視の期限 (監視タグの告知から 30 日)",
        "gauge",
        [({"symbol": s}, deadlines.get(s, 0) / 1000) for s in waiting],
    )

    positions = book.get("positions", {})
    gauge("monpump_positions", "保有中の数", len(positions))
    rows = {
        k: []
        for k in (
            "entry",
            "mark",
            "stop",
            "peak",
            "notional",
            "unrealized",
            "funding",
            "opened",
        )
    }
    for sym, p in positions.items():
        lab = {"symbol": sym}
        rows["entry"].append((lab, float(p["entry"])))
        rows["mark"].append((lab, float(p["mark"])))
        rows["stop"].append((lab, float(p["stop"])))
        rows["peak"].append((lab, float(p["peak"])))
        rows["notional"].append((lab, float(p["qty"] * p["entry"])))
        rows["unrealized"].append((lab, float(p["qty"] * (p["mark"] - p["entry"]))))
        rows["funding"].append((lab, float(p["funding"])))
        rows["opened"].append((lab, float(p["opened"] / 1000)))
    for key, help_ in (
        ("entry", "建値"),
        ("mark", "いまの価格"),
        ("stop", "決済する価格 (建値 -15% と最高値 -30% の高い方)"),
        ("peak", "建ててからの最高値"),
    ):
        out.metric(f"monpump_position_{key}_price", help_, "gauge", rows[key])
    out.metric(
        "monpump_position_notional_usdt", "建てた想定元本", "gauge", rows["notional"]
    )
    out.metric(
        "monpump_position_unrealized_usdt",
        "含み損益 (費用は含まない)",
        "gauge",
        rows["unrealized"],
    )
    out.metric(
        "monpump_position_funding_usdt",
        "受け取った資金調達料 (払いは負)",
        "gauge",
        rows["funding"],
    )
    out.metric(
        "monpump_position_opened_timestamp_seconds",
        "建てた時刻",
        "gauge",
        rows["opened"],
    )

    history = book.get("history", [])
    counts = {}
    for r in history:
        counts[r.get("action", "?")] = counts.get(r.get("action", "?"), 0) + 1
    out.metric(
        "monpump_events_total",
        "記録の数 (long=建てた, stop/delist=決済, expired=合図に間に合わず, no_perp=先物なし, skip=資金不足)",
        "counter",
        [({"action": a}, n) for a, n in sorted(counts.items())],
    )
    closed = [r for r in history if r.get("action") in CLOSES]
    gauge("monpump_closed_trades", "決済した回数", len(closed))
    gauge(
        "monpump_winning_trades",
        "決済のうち利益が出た回数",
        sum(r["pnl"] > 0 for r in closed),
    )
    gauge(
        "monpump_realized_pnl_usdt",
        "決済した取引の損益の合計 (費用と資金調達料を含む)",
        sum(r["pnl"] for r in closed),
    )
    opened = {}
    recent = []
    for r in history:
        if r.get("action") == "long":
            opened[r["symbol"]] = r
        elif r.get("action") in CLOSES:
            o = opened.pop(r["symbol"], {})
            recent.append((r, o))
    out.metric(
        "monpump_trade_close_timestamp_seconds",
        f"直近 {RECENT} 件の決済の時刻 (中身はラベル)",
        "gauge",
        [
            (
                {
                    "seq": i,
                    "symbol": r["symbol"],
                    "reason": r["action"],
                    "entry": f"{o.get('price', 0):.6g}",
                    "exit": f"{r['price']:.6g}",
                    "pnl_usdt": f"{r['pnl']:.2f}",
                    "opened": o.get("time", 0) // 1000,
                },
                r["time"] / 1000,
            )
            for i, (r, o) in enumerate(recent)
        ][-RECENT:],
    )
    return out.text()


def serve(port, path: Path):
    """127.0.0.1:<port> の GET /metrics にだけ答える。止まっても本体は巻き込まない"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404)
                return
            try:
                body = render(json.loads(path.read_text())).encode()
            except Exception:
                logger.exception("metrics unavailable")
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
