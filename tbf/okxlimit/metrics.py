"""
okxlimit の数字を Prometheus の形式で出す (Grafana で見る。deploy/monitoring/)。
127.0.0.1 でだけ待ち受ける。鍵や署名は出さない (指値・見積もり・状態だけ)
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable

from tbf.okxlimit.order import FILLED_STATE, STOPPED_STATE, SUBMITTED, UNSURE, WATCH, Engine, from_raw

STATES = (WATCH, SUBMITTED, UNSURE, FILLED_STATE, STOPPED_STATE)


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(
    engines: list[Engine], send: bool, poll_interval_sec: float, now: Callable[[], float] = time.time, configured: bool = True
) -> str:
    lines: list[str] = []

    def metric(name: str, help_: str, typ: str, rows: list[tuple[dict, float]]) -> None:
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {typ}")
        for labels, value in rows:
            lab = ",".join(f'{k}="{_esc(str(v))}"' for k, v in labels.items())
            lines.append(f"{name}{{{lab}}} {value}" if lab else f"{name} {value}")

    metric("okxlimit_up", "okxlimit が動いている", "gauge", [({}, 1)])
    metric("okxlimit_configured", "1 なら API キーがある。0 は鍵待ち (何もしていない)", "gauge", [({}, 1 if configured else 0)])
    metric("okxlimit_send_enabled", "1 なら本当に注文する。0 はドライラン", "gauge", [({}, 1 if send else 0)])
    metric("okxlimit_poll_interval_seconds", "見積もりを見に行く間隔", "gauge", [({}, poll_interval_sec)])
    metric("okxlimit_scrape_timestamp_seconds", "この数字を作った時刻", "gauge", [({}, round(now(), 3))])

    state_rows, info_rows, signed, limit, quoted, gap, last, errs = [], [], [], [], [], [], [], []
    for e in engines:
        o = {"order": e.cfg.name}
        cur = e.state["state"]
        state_rows += [({**o, "state": s}, 1 if s == cur else 0) for s in STATES]
        errs.append((o, e.errors))
        look = e.last_look
        if look is None:
            continue
        info_rows.append(({**o, "chain": e.cfg.chain, "sell": look.sell_symbol, "buy": look.buy_symbol}, 1))
        need = from_raw(look.need_raw, look.buy_decimals)
        got = from_raw(look.signed_min_raw, look.buy_decimals)
        signed.append((o, float(got)))
        limit.append((o, float(need)))
        quoted.append((o, float(from_raw(look.quoted_raw, look.buy_decimals))))
        if need:
            gap.append((o, round(float((got / need - 1) * 100), 6)))
        if e.last_quote_at is not None:
            last.append((o, round(e.last_quote_at, 3)))

    metric("okxlimit_order_state", "指値の状態 (今の状態だけ 1)", "gauge", state_rows)
    metric("okxlimit_order_info", "指値のチェーンとトークン", "gauge", info_rows)
    metric("okxlimit_order_signed_min_receive", "署名する最低受取量 (買うトークンの枚数)", "gauge", signed)
    metric("okxlimit_order_limit_receive", "指値 = 受け取りたい量の下限 (買うトークンの枚数)", "gauge", limit)
    metric("okxlimit_order_quoted_receive", "見積もりの受取量 (目安)", "gauge", quoted)
    metric("okxlimit_order_gap_percent", "最低受取量が指値からどれだけ離れているか。0 以上で指値に届いている", "gauge", gap)
    metric("okxlimit_order_last_quote_timestamp_seconds", "最後に見積もりが取れた時刻", "gauge", last)
    metric("okxlimit_order_errors_total", "起動してからのエラーの回数", "counter", errs)
    return "\n".join(lines) + "\n"


async def serve(port: int, body: Callable[[], str]) -> asyncio.base_events.Server:
    """GET /metrics だけに答える小さな HTTP サーバー (標準ライブラリだけ)"""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            while (await asyncio.wait_for(reader.readline(), timeout=5)) not in (b"\r\n", b"\n", b""):
                pass
            parts = line.decode("latin-1").split()
            if len(parts) >= 2 and parts[0] == "GET" and parts[1].split("?")[0] == "/metrics":
                status, data, ctype = "200 OK", body().encode(), "text/plain; version=0.0.4; charset=utf-8"
            else:
                status, data, ctype = "404 Not Found", b"not found\n", "text/plain"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data
            )
            await writer.drain()
        except Exception:  # noqa: BLE001  見張りの本体を巻き込まない
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", port)
