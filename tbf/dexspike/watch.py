"""
OKX DEX の WebSocket で 1 秒足を受け、1 秒で大きく動いた瞬間を拾って記録する。発注はしない (見るだけ)。

拾う条件 (どれか 1 つ):
  - 1 本の 1 秒足の中で 高値 / 安値 - 1 >= threshold %
  - 前の 1 秒足の終値から、この足の高値か安値までの差 >= threshold %

接続先とやり方は OKX DEX の WebSocket (wss://wsdex.okx.com/ws/v6/dex)。公式文書では未確認で、
第三者のまとめ (github.com/Sarnav07/Nexus.AI の okx-dex-market/references/ws-protocol.md) に合わせて書いた。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

WS_URL = "wss://wsdex.okx.com/ws/v6/dex"
PAXG = "1:0x45804880de22913dafe09f4980848ece6ecbaf78"
PING_SEC = 25
RECONNECT_SEC = 3
#: Grafana (Prometheus は 1 分に 1 回集める) に出す「直近の窓」の長さ。1 分の中の 1 秒のヒゲを取りこぼさないように
WINDOW_SEC = 60
#: Grafana の表に出す、拾った瞬間の件数
RECENT_SPIKES = 50


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def login_message(api_key: str, secret_key: str, passphrase: str, now: float) -> dict:
    """sign = Base64(HMAC-SHA256(secret, timestamp(秒) + "GET/users/self/verify"))"""
    ts = str(int(now))
    sign = base64.b64encode(hmac.new(secret_key.encode(), (ts + "GET/users/self/verify").encode(), hashlib.sha256).digest()).decode()
    return {"op": "login", "args": [{"apiKey": api_key, "passphrase": passphrase, "timestamp": ts, "sign": sign}]}


@dataclass
class Candle:
    ts: int  # 足の始まり (ミリ秒)
    o: float
    h: float
    l: float
    c: float
    vol_usd: float

    @classmethod
    def parse(cls, d: dict) -> "Candle":
        return cls(int(d["ts"]), float(d["o"]), float(d["h"]), float(d["l"]), float(d["c"]), float(d.get("volUsd") or 0))

    def row(self) -> dict:
        return {"ts": self.ts, "o": self.o, "h": self.h, "l": self.l, "c": self.c, "volUsd": self.vol_usd}


def spike(c: Candle, prev_close: Optional[float]) -> Optional[dict]:
    """1 秒でどれだけ動いたか (%)。range = 足の中の幅、up / down = 前の終値から高値・安値まで"""
    if c.l <= 0:
        return None
    out = {"range": (c.h / c.l - 1) * 100}
    if prev_close:
        out["up"] = (c.h / prev_close - 1) * 100
        out["down"] = (c.l / prev_close - 1) * 100
    return out


def biggest(m: dict) -> float:
    return max(m["range"], m.get("up", 0), -m.get("down", 0))


def hit(m: dict, threshold: float) -> bool:
    return biggest(m) >= threshold


class Recorder:
    """1 秒足は同じ ts で何度も届く (confirm=0 が途中、1 が確定)。ts が変わった時点で前の足を確定として扱う"""

    def __init__(
        self, out_dir: Path, name: str, threshold: float, save_candles: bool = True, now: Callable[[], float] = time.time
    ) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        self.candles_path = out_dir / f"{name}_1s.jsonl"
        self.spikes_path = out_dir / f"{name}_spikes.jsonl"
        self.threshold = threshold
        self.save_candles = save_candles
        self.now = now
        self.cur: Optional[Candle] = None
        self.prev_close: Optional[float] = None
        self.n = 0
        self.n_spikes = 0
        self.max_range = 0.0
        self.last_price: Optional[float] = None
        self.last_candle_at: Optional[float] = None
        # 直近 WINDOW_SEC 秒の確定した足と、その動き。Grafana には窓の中の最大を出す
        self.window: deque[tuple[Candle, dict]] = deque()
        # 拾った瞬間。再起動しても続くように、記録のファイルから読み直す
        self.recent: deque[dict] = deque(maxlen=RECENT_SPIKES)
        self.spikes_total = 0
        if self.spikes_path.exists():
            for line in self.spikes_path.read_text().splitlines():
                if line.strip():
                    self.spikes_total += 1
                    self.recent.append({"seq": self.spikes_total, **json.loads(line)})

    def push(self, c: Candle, confirmed: bool) -> None:
        if self.cur is not None and c.ts != self.cur.ts:
            self._close(self.cur)
        self.cur = c
        self.last_price = c.c
        self.last_candle_at = self.now()
        if confirmed:
            self._close(c)
            self.cur = None

    def flush(self) -> None:
        if self.cur is not None:
            self._close(self.cur)
            self.cur = None

    def windowed(self) -> list[tuple[Candle, dict]]:
        """直近 WINDOW_SEC 秒に確定した足 (古いものは捨てる)"""
        cut = (self.now() - WINDOW_SEC) * 1000
        while self.window and self.window[0][0].ts < cut:
            self.window.popleft()
        return list(self.window)

    def _close(self, c: Candle) -> None:
        m = spike(c, self.prev_close)
        self.prev_close = c.c
        self.n += 1
        if self.save_candles:
            with self.candles_path.open("a") as f:
                f.write(json.dumps(c.row()) + "\n")
        if m is None:
            return
        self.window.append((c, m))
        self.max_range = max(self.max_range, biggest(m))
        if hit(m, self.threshold):
            self.n_spikes += 1
            self.spikes_total += 1
            moves = "  ".join(f"{k} {v:+.2f}%" for k, v in m.items())
            when = time.strftime("%H:%M:%S", time.localtime(c.ts / 1000))
            _log(f"動いた {when}  o {c.o:.4f} h {c.h:.4f} l {c.l:.4f} c {c.c:.4f}  {moves}  ${c.vol_usd:,.0f}")
            row = {**c.row(), **{k: round(v, 4) for k, v in m.items()}}
            self.recent.append({"seq": self.spikes_total, **row})
            with self.spikes_path.open("a") as f:
                f.write(json.dumps(row) + "\n")


class Status:
    """Grafana に出すための、つながり具合"""

    def __init__(self, token: str, threshold: float, configured: bool) -> None:
        self.token = token
        self.threshold = threshold
        self.configured = configured
        self.connected = False
        self.reconnects = 0


async def run(token: str, creds: list[str], rec: Recorder, status: Status, stop: asyncio.Event) -> None:
    import websockets  # 依存。見るときだけ要る

    chain, addr = token.split(":", 1)
    sub = {"channel": "dex-token-candle1s", "chainIndex": chain, "tokenContractAddress": addr.lower()}
    while not stop.is_set():
        try:
            async with websockets.connect(WS_URL, ping_interval=None, open_timeout=15) as ws:
                await ws.send(json.dumps(login_message(*creds, time.time())))
                ack = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if ack.get("event") != "login" or str(ack.get("code")) != "0":
                    raise SystemExit(f"ログインできない: {ack}")
                await ws.send(json.dumps({"op": "subscribe", "args": [sub]}))
                status.connected = True
                _log(f"つないだ: {token} の 1 秒足。{rec.threshold}% 以上を拾う")
                last_ping = time.monotonic()
                while not stop.is_set():
                    if time.monotonic() - last_ping >= PING_SEC:
                        await ws.send("ping")
                        last_ping = time.monotonic()
                    try:
                        raw = await asyncio.wait_for(ws.recv(), 1)
                    except asyncio.TimeoutError:
                        continue
                    if raw == "pong":
                        continue
                    msg = json.loads(raw)
                    if msg.get("event") == "error":
                        raise SystemExit(f"購読できない: {msg}")
                    if msg.get("event"):
                        continue
                    for d in msg.get("data") or []:
                        rec.push(Candle.parse(d), str(d.get("confirm")) == "1")
        except SystemExit:
            raise
        except Exception as ex:  # noqa: BLE001  切れたらつなぎ直す
            rec.flush()
            status.reconnects += 1
            _log(f"切れた ({type(ex).__name__}: {ex})。{RECONNECT_SEC} 秒後につなぎ直す")
        finally:
            status.connected = False
        try:
            await asyncio.wait_for(stop.wait(), RECONNECT_SEC)
        except asyncio.TimeoutError:
            pass
