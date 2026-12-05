"""
OKX DEX (Intent 注文) で指値を出す。見積もりを見張り、指値に届いたら署名して注文する。ガス代は要らない (約定はソルバーが行う)
  python -m tbf.okxlimit check                 設定と API キーの確認、いまの見積もりを 1 回表示
  python -m tbf.okxlimit approve               売るトークンの承認 (approve) に要る tx の中身を表示 (送るのは自分のウォレットで)
  python -m tbf.okxlimit run                   見張る。指値に届いても注文しない (ドライラン)
  python -m tbf.okxlimit run --send            見張って、届いたら本当に注文する (秘密鍵が要る)
  python -m tbf.okxlimit status                指値ごとの状態と、出した注文のいまの状態
  python -m tbf.okxlimit cancel --order <名前>  出ている注文を取り消す (秘密鍵が要る)
  python -m tbf.okxlimit reset --order <名前>   約定済み・停止中の指値を、もう一度見張れるように戻す
  python -m tbf.okxlimit config                設定ファイルが読めるかだけ確かめる (鍵も通信も要らない。サーバーの更新前のチェック用)
共通オプション: --config okxlimit.toml
環境変数: OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE (OKX の開発者ポータルで作る)、
          OKXLIMIT_PRIVATE_KEY (--send と cancel のときだけ。ファイルやログには書かない)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time

from tbf.http import UrllibHttp, request_retrying
from tbf.okxlimit import metrics
from tbf.okxlimit.client import STATUS_TEXT, Credentials, OkxDex
from tbf.okxlimit.order import SUBMITTED, WATCH, Config, Engine, StateStore, load_config, to_raw
from tbf.okxlimit.signer import EthAccountSigner


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class _RetryHttp:
    """429 / 5xx は少し待って取り直す。注文 (POST) は取り直さない: 二重に出る恐れがあるので、失敗は呼び出し側に返す"""

    def __init__(self, inner: UrllibHttp) -> None:
        self.inner = inner

    async def request(self, method, url, headers=None, body=None):
        if method != "GET":
            return await self.inner.request(method, url, headers, body)
        return await request_retrying(self.inner, method, url, headers, body)


_API_KEYS = ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE")


def _missing_keys() -> list[str]:
    return [k for k in _API_KEYS if not os.environ.get(k)]


def _api() -> OkxDex:
    missing = _missing_keys()
    if missing:
        raise SystemExit(f"環境変数が無い: {', '.join(missing)}")
    creds = Credentials(os.environ["OKX_API_KEY"], os.environ["OKX_SECRET_KEY"], os.environ["OKX_PASSPHRASE"])
    return OkxDex(_RetryHttp(UrllibHttp(timeout=20)), creds)


def _signer(cfg: Config) -> EthAccountSigner:
    key = os.environ.get("OKXLIMIT_PRIVATE_KEY")
    if not key:
        raise SystemExit("環境変数 OKXLIMIT_PRIVATE_KEY が無い")
    signer = EthAccountSigner(key)
    if signer.address.lower() != cfg.wallet:
        raise SystemExit(f"秘密鍵のアドレス ({signer.address}) が設定の wallet ({cfg.wallet}) と違う")
    return signer


def _engines(cfg: Config, api: OkxDex, store: StateStore, signer) -> list[Engine]:
    return [Engine(o, cfg.wallet, api, store, signer, _log, time.time) for o in cfg.orders]


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tbf.okxlimit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "approve", "run", "status", "cancel", "reset", "config"])
    ap.add_argument("--config", default="okxlimit.toml")
    ap.add_argument("--send", action="store_true", help="run で本当に注文する (無ければドライラン)")
    ap.add_argument("--order", default=None, help="cancel / reset の対象 (orders の name)")
    ap.add_argument(
        "--metrics-port", type=int, default=int(os.environ.get("OKXLIMIT_METRICS_PORT") or 0),
        help="run のとき、この番号で 127.0.0.1:<port>/metrics を出す (Grafana 用。0 なら出さない。環境変数 OKXLIMIT_METRICS_PORT)",
    )
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    if a.command == "config":
        _log(f"設定は読めた: {', '.join(o.name for o in cfg.orders)}")
        return 0
    if a.command == "run" and a.metrics_port and _missing_keys():
        # サーバーの常駐 (deploy/services/okxlimit.service): 鍵がまだ無くても落ちずに待ち、「鍵が無い」を Grafana に出す。
        # 落ちて起こし直されるのを繰り返すより、何が足りないかが見える
        return await _wait_unconfigured(a.metrics_port, cfg, _missing_keys())
    store = StateStore(cfg.state_path)
    by_name = {o.name: o for o in cfg.orders}
    if a.command in ("cancel", "reset") and a.order not in by_name:
        ap.error(f"--order に指値の名前を付ける ({', '.join(by_name)})")

    if a.command == "reset":
        st = store.get(a.order)
        if st["state"] == SUBMITTED:
            raise SystemExit("注文が出たまま。先に cancel するか、結果が出るのを待つ")
        store.put(a.order, state=WATCH)
        _log(f"{a.order}: 見張りに戻した (前の状態: {st['state']})")
        return 0

    api = _api()

    if a.command == "check":
        for e in _engines(cfg, api, store, None):
            _, look = await e._quote()
            _log(f"{e.cfg.name}: {'指値に届いている' if look.hit else '待ち'}  {look.text()}  (状態: {e.state['state']})")
        return 0

    if a.command == "approve":
        for e in _engines(cfg, api, store, None):
            _, look = await e._quote()
            tx = await api.approve_tx(e.cfg.chain, e.cfg.sell, to_raw(e.cfg.sell_amount, look.sell_decimals))
            _log(f"{e.cfg.name}: {look.sell_symbol} を {e.cfg.sell_amount} 枚ぶん承認する tx (自分のウォレットから送る)")
            print(f"  送り先 (to) : {e.cfg.sell}   <- 売るトークンのコントラクト")
            print(f"  承認先      : {tx.get('dexContractAddress')}   <- OKX が返した承認先。送る前に公式の一覧と照らす")
            print(f"  data        : {tx.get('data')}")
            print(f"  ガスの目安  : gasLimit {tx.get('gasLimit')} / gasPrice {tx.get('gasPrice')} wei")
        return 0

    if a.command == "status":
        for o in cfg.orders:
            st = store.get(o.name)
            line = f"{o.name}: {st['state']}"
            if st.get("order_uid"):
                res = await api.order_status(st["order_uid"])
                line += f" / 注文 {STATUS_TEXT.get(int(res.get('status', 99)), res.get('status'))}  orderUid {st['order_uid']}"
            _log(line)
        return 0

    if a.command == "cancel":
        st = store.get(a.order)
        if st["state"] != SUBMITTED:
            raise SystemExit(f"{a.order}: 出ている注文が無い (状態: {st['state']})")
        signer = _signer(cfg)
        sign_data = await api.cancel_signdata(cfg.wallet, st["order_uid"])
        msg = sign_data.get("message") or {}
        if sign_data.get("primaryType") != "CancelOrder" or msg.get("orderUid") != st["order_uid"]:
            raise SystemExit("取り消しの署名データが、頼んだ注文のものではない。署名しない")
        res = await api.cancel_order(cfg.wallet, st["order_uid"], signer.sign_typed_data(sign_data))
        _log(f"{a.order}: 取り消し {res.get('status')}。status で結果を確かめる")
        return 0

    # run
    signer = _signer(cfg) if a.send else None
    engines = _engines(cfg, api, store, signer)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    server = None
    if a.metrics_port:
        server = await metrics.serve(a.metrics_port, lambda: metrics.render(engines, a.send, cfg.poll_interval_sec))
        _log(f"数字を http://127.0.0.1:{a.metrics_port}/metrics に出す")
    _log(f"{'本番 (届いたら注文する)' if a.send else 'ドライラン (注文しない)'}: {', '.join(e.cfg.name for e in engines)} を {cfg.poll_interval_sec} 秒ごとに見る")
    while not stop.is_set() and not all(e.done for e in engines):
        for e in engines:
            try:
                await e.step()
            except Exception as ex:  # noqa: BLE001
                e.errors += 1
                _log(f"{e.cfg.name}: {type(ex).__name__}: {ex}")
        try:
            await asyncio.wait_for(stop.wait(), timeout=cfg.poll_interval_sec)
        except asyncio.TimeoutError:
            pass
    if server is not None and not stop.is_set():
        # 常駐のときは、全部終わっても止まらない。最後の状態 (約定・停止) を Grafana に出し続ける。
        # もう一度見張らせるには reset してから再起動 (docs/okxlimit.md)
        _log("全部の指値が終わった。状態を出したまま待つ (もう一度使うなら reset してから再起動)")
        await stop.wait()
    else:
        _log("全部の指値が終わった" if all(e.done for e in engines) else "止めた (出ている注文は期限まで生きている。status で確かめる)")
    if server is not None:
        server.close()
        await server.wait_closed()
    return 0


async def _wait_unconfigured(port: int, cfg: Config, missing: list[str], stop: asyncio.Event | None = None) -> int:
    """鍵が無いあいだ、何もせずに待つ (見積もりも注文もしない)。鍵を書いて再起動すると普通に動く"""
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    server = await metrics.serve(port, lambda: metrics.render([], False, cfg.poll_interval_sec, configured=False))
    _log(f"鍵が無いので待つ (何もしない): {', '.join(missing)} を /etc/trade-bot/okxlimit.env に書いて再起動する")
    await stop.wait()
    server.close()
    await server.wait_closed()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
