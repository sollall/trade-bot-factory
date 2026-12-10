"""
OKX DEX の 1 秒足を REST で数十秒ごとにまとめて取り、1 秒で大きく動いた瞬間を拾う。見るだけで発注はしない
  python -m tbf.dexspike                                  PAXG (Ethereum) を 2% で、Ctrl-C まで
  python -m tbf.dexspike --threshold 0.5 --hours 24
  python -m tbf.dexspike --token 501:So11111111111111111111111111111111111111112 --threshold 1     Solana の wSOL を 1% で
  python -m tbf.dexspike --poll-sec 30                    30 秒ごとに取りに行く (既定。27 秒より短いと無料枠の月 10 万回を超える)
  python -m tbf.dexspike --metrics-port 8791             Grafana 用の数字を 127.0.0.1:8791/metrics に出す (常駐のとき)
  python -m tbf.dexspike --check                          設定と依存の確認だけ (つながない)
1 秒足は <out>/<token>_1s.jsonl (--no-save-candles で書かない)、拾ったものは <out>/<token>_spikes.jsonl に残る。
環境変数: OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE (okxlimit と同じキー。署名に使う)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time
from pathlib import Path

from tbf.dexspike import metrics
from tbf.dexspike.watch import PAXG, POLL_SEC, Recorder, Status, _log, fetch_limit, run, valid_token
from tbf.http import UrllibHttp

KEYS = ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE")


def _parse(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="python -m tbf.dexspike", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--token", default=os.environ.get("DEXSPIKE_TOKEN") or PAXG, help="チェーン番号:コントラクト (既定は Ethereum の PAXG。Solana は 501:ミントのアドレス)")
    ap.add_argument("--threshold", type=float, default=float(os.environ.get("DEXSPIKE_THRESHOLD") or 2.0), help="拾う動きの大きさ (%%)")
    ap.add_argument("--hours", type=float, default=0, help="この時間で止める (0 は止めるまで)")
    ap.add_argument("--out", default=os.environ.get("DEXSPIKE_OUT") or "data/dex_spike")
    ap.add_argument("--no-save-candles", action="store_true", help="1 秒足を全部は書かない (拾ったものだけ書く。常駐向け)")
    ap.add_argument("--metrics-port", type=int, default=int(os.environ.get("DEXSPIKE_METRICS_PORT") or 0))
    ap.add_argument("--poll-sec", type=float, default=float(os.environ.get("DEXSPIKE_POLL_SEC") or POLL_SEC), help="何秒ごとに取りに行くか")
    ap.add_argument("--check", action="store_true", help="設定と依存を確かめるだけ")
    a = ap.parse_args(argv)
    if not valid_token(a.token):
        ap.error("--token は 1:0x... か 501:So111... (チェーン番号:コントラクト) の形で")
    if a.threshold <= 0:
        ap.error("--threshold は正の数")
    if not 1 <= a.poll_sec <= 250:
        ap.error("--poll-sec は 1 から 250 (1 回に取れるのは 299 本まで)")
    return a


async def main(argv: list[str]) -> int:
    a = _parse(argv)
    if a.check:
        per_month = 31 * 86400 / a.poll_sec
        print(f"ok: {a.token} を {a.threshold}% で、{a.poll_sec:g} 秒ごとに {fetch_limit(a.poll_sec)} 本ずつ取る (月 {per_month:,.0f} 回)")
        return 0

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    if a.hours > 0:
        loop.call_later(a.hours * 3600, stop.set)

    creds = [os.environ.get(k, "") for k in KEYS]
    st = Status(a.token, a.threshold, configured=all(creds))
    if not st.configured:
        missing = ", ".join(k for k, v in zip(KEYS, creds) if not v)
        if not a.metrics_port:
            raise SystemExit(f"環境変数が無い: {missing}")
        # 常駐のとき: 鍵が無くても落ちずに「鍵待ち」を Grafana に出して待つ
        server = await metrics.serve(a.metrics_port, lambda: metrics.render(None, st))
        _log(f"鍵が無いので待つ (何もしない): {missing} を /etc/trade-bot/dexspike.env に書いて再起動する")
        await stop.wait()
        server.close()
        await server.wait_closed()
        return 0

    name = a.token.replace(":", "_")[:20]
    rec = Recorder(Path(a.out), name, a.threshold, save_candles=not a.no_save_candles)
    server = None
    if a.metrics_port:
        server = await metrics.serve(a.metrics_port, lambda: metrics.render(rec, st))
        _log(f"数字を http://127.0.0.1:{a.metrics_port}/metrics に出す")
    started = time.time()
    try:
        await run(a.token, creds, rec, st, stop, UrllibHttp(timeout=20), a.poll_sec)
    finally:
        rec.flush()
        mins = (time.time() - started) / 60
        _log(f"止めた: {mins:.0f} 分で 1 秒足 {rec.n} 本、{a.threshold}% 以上 {rec.n_spikes} 回、1 秒の最大の動き {rec.max_range:.2f}%")
        _log(f"記録: {rec.candles_path if rec.save_candles else '(1 秒足は書いていない)'} / {rec.spikes_path}")
        if server is not None:
            server.close()
            await server.wait_closed()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
