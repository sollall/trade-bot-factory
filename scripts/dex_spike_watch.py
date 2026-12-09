"""
OKX DEX の WebSocket で 1 秒足を受け、1 秒で大きく動いた瞬間を拾って記録する。発注はしない (見るだけ)。

  python scripts/dex_spike_watch.py                       # PAXG (Ethereum) を 2% で見る
  python scripts/dex_spike_watch.py --threshold 0.5 --hours 24
  python scripts/dex_spike_watch.py --token 1:0x45804880de22913dafe09f4980848ece6ecbaf78 --out data/dex_spike

拾う条件 (どれか 1 つ):
  - 1 本の 1 秒足の中で 高値 / 安値 - 1 >= threshold %
  - 前の 1 秒足の終値から、この足の高値か安値までの差 >= threshold %
1 秒足は全部 <out>/<token>_1s.jsonl に、拾ったものは <out>/<token>_spikes.jsonl にも書く (後でチャートにできる)。

環境変数: OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE (okxlimit と同じキー。ログインに使う)
接続先とやり方は OKX DEX の WebSocket (wss://wsdex.okx.com/ws/v6/dex)。公式文書では未確認で、
第三者のまとめ (github.com/Sarnav07/Nexus.AI の okx-dex-market/references/ws-protocol.md) に合わせて書いた。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

WS_URL = "wss://wsdex.okx.com/ws/v6/dex"
PAXG = "1:0x45804880de22913dafe09f4980848ece6ecbaf78"
PING_SEC = 25
RECONNECT_SEC = 3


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


def hit(m: dict, threshold: float) -> bool:
    return m["range"] >= threshold or m.get("up", 0) >= threshold or -m.get("down", 0) >= threshold


class Recorder:
    """1 秒足は同じ ts で何度も届く (confirm=0 が途中、1 が確定)。ts が変わった時点で前の足を確定として書く"""

    def __init__(self, out_dir: Path, name: str, threshold: float) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        self.candles_path = out_dir / f"{name}_1s.jsonl"
        self.spikes_path = out_dir / f"{name}_spikes.jsonl"
        self.threshold = threshold
        self.cur: Optional[Candle] = None
        self.prev_close: Optional[float] = None
        self.n = 0
        self.n_spikes = 0
        self.max_range = 0.0

    def push(self, c: Candle, confirmed: bool) -> None:
        if self.cur is not None and c.ts != self.cur.ts:
            self._close(self.cur)
        self.cur = c
        if confirmed:
            self._close(c)
            self.cur = None

    def flush(self) -> None:
        if self.cur is not None:
            self._close(self.cur)
            self.cur = None

    def _close(self, c: Candle) -> None:
        m = spike(c, self.prev_close)
        self.prev_close = c.c
        self.n += 1
        with self.candles_path.open("a") as f:
            f.write(json.dumps(c.row()) + "\n")
        if m is None:
            return
        self.max_range = max(self.max_range, m["range"], m.get("up", 0), -m.get("down", 0))
        if hit(m, self.threshold):
            self.n_spikes += 1
            moves = "  ".join(f"{k} {v:+.2f}%" for k, v in m.items())
            when = time.strftime("%H:%M:%S", time.localtime(c.ts / 1000))
            _log(f"動いた {when}  o {c.o:.4f} h {c.h:.4f} l {c.l:.4f} c {c.c:.4f}  {moves}  ${c.vol_usd:,.0f}")
            with self.spikes_path.open("a") as f:
                f.write(json.dumps({**c.row(), **{k: round(v, 4) for k, v in m.items()}}) + "\n")


async def run(args, rec: Recorder, stop: asyncio.Event) -> None:
    import websockets  # 依存。見るときだけ要る

    chain, token = args.token.split(":", 1)
    sub = {"channel": "dex-token-candle1s", "chainIndex": chain, "tokenContractAddress": token.lower()}
    creds = [os.environ.get(k, "") for k in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE")]
    if not all(creds):
        raise SystemExit("環境変数 OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE が要る")
    while not stop.is_set():
        try:
            async with websockets.connect(WS_URL, ping_interval=None, open_timeout=15) as ws:
                await ws.send(json.dumps(login_message(*creds, time.time())))
                ack = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if ack.get("event") != "login" or str(ack.get("code")) != "0":
                    raise SystemExit(f"ログインできない: {ack}")
                await ws.send(json.dumps({"op": "subscribe", "args": [sub]}))
                _log(f"つないだ: {args.token} の 1 秒足。{args.threshold}% 以上を拾う")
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
            _log(f"切れた ({type(ex).__name__}: {ex})。{RECONNECT_SEC} 秒後につなぎ直す")
            try:
                await asyncio.wait_for(stop.wait(), RECONNECT_SEC)
            except asyncio.TimeoutError:
                pass


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--token", default=PAXG, help="チェーン番号:コントラクト (既定は Ethereum の PAXG)")
    ap.add_argument("--threshold", type=float, default=2.0, help="拾う動きの大きさ (%%)")
    ap.add_argument("--hours", type=float, default=0, help="この時間で止める (0 は Ctrl-C まで)")
    ap.add_argument("--out", default="data/dex_spike")
    args = ap.parse_args(argv)

    name = args.token.replace(":", "_")[:20]
    rec = Recorder(Path(args.out), name, args.threshold)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    if args.hours > 0:
        loop.call_later(args.hours * 3600, stop.set)
    started = time.time()
    try:
        await run(args, rec, stop)
    finally:
        rec.flush()
        mins = (time.time() - started) / 60
        _log(f"止めた: {mins:.0f} 分で 1 秒足 {rec.n} 本、{args.threshold}% 以上 {rec.n_spikes} 回、1 秒の最大の動き {rec.max_range:.2f}%")
        _log(f"記録: {rec.candles_path} / {rec.spikes_path}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
