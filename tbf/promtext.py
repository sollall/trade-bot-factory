"""
常駐の道具 (gap-paradex・monpump など) が Grafana 用の数字を出すための共通部品。
Prometheus のテキスト形式を組み立てる道具と、127.0.0.1 で GET /metrics にだけ答える小さな HTTP サーバー (標準ライブラリだけ)
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Callable


def esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def price_text(v: float) -> str:
    """表に出す値段。有効 6 桁で、小さい値段も 1.2e-05 ではなく 0.000012 と書く"""
    return format(Decimal(f"{v:.6g}"), "f")


class Lines:
    """metric(...) を並べて、最後に text() で本文にする"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def metric(self, name: str, help_: str, typ: str, rows: list[tuple[dict, float]]) -> None:
        self.lines.append(f"# HELP {name} {help_}")
        self.lines.append(f"# TYPE {name} {typ}")
        for labels, value in rows:
            lab = ",".join(f'{k}="{esc(str(v))}"' for k, v in labels.items())
            self.lines.append(f"{name}{{{lab}}} {value}" if lab else f"{name} {value}")

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


async def serve(port: int, body: Callable[[], str]) -> asyncio.base_events.Server:
    """GET /metrics だけに答える小さな HTTP サーバー。127.0.0.1 でだけ待ち受ける"""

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
