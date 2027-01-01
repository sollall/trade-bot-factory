"""
Paradex に Binance から離した指値を置き、刺さったら Binance でヘッジして Paradex の指値で閉じる (いまは paper だけ)
  python -m tbf.pdxgap check [--seconds 30]   公開 API と WebSocket が読めるか、銘柄の対応、置く値段の例 (数分で終わる。状態は書かない)
  python -m tbf.pdxgap run                    動かす (Ctrl-C / SIGTERM で止める)。状態は --state のファイルに残し、再起動しても続く
  python -m tbf.pdxgap report [--hours 24]    run の記録を集計
  python -m tbf.pdxgap config                 設定ファイルが読めるかだけ確かめる (通信しない)
共通オプション: --config pdxgap.toml --state data/pdxgap/state.json
run のオプション: --metrics-port <番号> で 127.0.0.1:<番号>/metrics に Grafana 用の数字を出す
環境変数: PDXGAP_CONFIG / PDXGAP_STATE / PDXGAP_METRICS_PORT
mode = "live" はまだ作っていない (起動を断る)。中身は docs/pdxgap.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time

from tbf.pdxgap import metrics
from tbf.pdxgap.broker import check_mode, make_broker
from tbf.pdxgap.config import Config, load_config
from tbf.pdxgap.feeds import (
    BN_WS_BOOK, BN_WS_TRADE, BnConn, FeedStatus, PdxConn, Rest, bn_stream_symbol, now_ms, split_channels,
)
from tbf.pdxgap.market import MarketData, MarketInfo, Scheduler, map_universe
from tbf.pdxgap.report import build_report, read_episodes
from tbf.pdxgap.state import StateStore
from tbf.pdxgap.strategy import Engine
from tbf.promtext import serve

PREMIUM_EVERY_SEC = 60
UNIVERSE_EVERY_SEC = 3600
SUMMARY_EVERY_SEC = 600


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


async def load_universe(rest: Rest, cfg: Config) -> tuple[list[MarketInfo], list[str], list[dict], list[dict]]:
    """戻り値: (対応した銘柄, 対応が無い Paradex の銘柄, Paradex の summary, Binance の premiumIndex)"""
    pdx = await rest.pdx_markets()
    bn = await rest.bn_exchange_info()
    infos, miss = map_universe(pdx, bn, cfg.markets)
    summary = await rest.pdx_summary()
    premium = await rest.bn_premium()
    return infos, miss, summary, premium


def _apply_marks(md: MarketData, summary: list[dict]) -> None:
    for s in summary:
        if s.get("mark_price") and s.get("symbol"):
            md.marks[s["symbol"]] = float(s["mark_price"])
            md.mark_times[s["symbol"]] = now_ms()


def _wire(eng: Engine, md: MarketData, markets: list[str], symbols: list[str]) -> tuple[list[PdxConn], list[BnConn]]:
    def on_open(ms: list[str]) -> None:
        for m in ms:
            md.book(m).invalidate()

    pdx = [
        PdxConn(f"paradex{i}", ch, eng.on_pdx_frame, on_open, eng.on_trades_down, eng.on_trades_up)
        for i, ch in enumerate(split_channels(markets))
    ]

    # Binance の値は、入れる前に予定の用事を受け取った時刻まで進める (予定時刻より後の値を使わないため)
    def on_book(t: int, raw: str) -> None:
        sym = bn_stream_symbol(raw)
        if sym:
            eng.on_bn_quote_raw(sym, t, raw)

    def on_trade(t: int, raw: str) -> None:
        try:
            d = json.loads(raw).get("data") or {}
            sym, px, T = d["s"], float(d["p"]), int(d["T"])
        except (ValueError, KeyError, TypeError):
            return
        eng.on_bn_trade(sym, t, T, px)

    bn = [BnConn("binance_book", BN_WS_BOOK, "bookTicker", symbols, on_book), BnConn("binance_trade", BN_WS_TRADE, "aggTrade", symbols, on_trade)]
    return pdx, bn


async def cmd_check(cfg: Config, seconds: float) -> int:
    ok = True
    rest = Rest()
    try:
        infos, miss, summary, premium = await load_universe(rest, cfg)
    except Exception as e:  # noqa: BLE001
        _log(f"NG: 銘柄一覧が取れない: {type(e).__name__}: {e}")
        return 1
    md, sched = MarketData(), Scheduler(now_ms())
    eng = Engine(cfg, md, make_broker(cfg, md, sched), sched, log=_log)
    eng.set_markets(infos)
    _apply_marks(md, summary)
    eng.on_bn_premium(premium, now_ms())
    bad = eng.check_ratios()
    _log(f"対応した銘柄 {len(infos)} (Paradex にあって Binance に無い {len(miss)}: {' '.join(miss) or 'なし'})")
    _log(f"外す銘柄: {', '.join(f'{m} ({why})' for m, why in sorted(eng.excluded.items()) if m in eng.markets) or 'なし'}"
         f"{' (値段の比で外した: ' + ' '.join(bad) + ')' if bad else ''}")
    states: dict[str, int] = {}
    for m in eng.markets:
        s = eng.tradable(m) or "tradable"
        states[s] = states.get(s, 0) + 1
    _log(f"入口を置ける銘柄: {states.get('tradable', 0)} / {len(eng.markets)} ({', '.join(f'{k} {v}' for k, v in sorted(states.items()))})")
    if not infos:
        return 1

    sample = [m for m in ("BTC-USD-PERP", "ETH-USD-PERP") if m in eng.markets] or list(eng.markets)[:2]
    _log(f"WebSocket を {seconds:g} 秒読む: {', '.join(sample)}")
    pdx, bn = _wire(eng, md, sample, [eng.markets[m].bn for m in sample])
    stop = asyncio.Event()
    tasks = [asyncio.create_task(c.run(stop)) for c in pdx + bn]
    eng.start(now_ms())
    t_end = time.time() + seconds
    while time.time() < t_end:
        eng.advance(now_ms())
        await asyncio.sleep(0.1)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)

    for c in pdx + bn:
        st = c.status
        _log(f"{st.name}: 受信 {st.messages} 件、解読できない {st.decode_errors}、つなぎ直し {st.reconnects}")
        if st.messages == 0 or st.decode_errors:
            ok = False
    _log(f"Paradex の約定 {eng.counters.get('pdx_trades')} 件、板の連番の欠け {eng.counters.get('book_seq_gaps')} 件")
    for m in sample:
        info, b = eng.markets[m], md.book(m)
        ref = md.ref_price(info, now_ms(), cfg.max_ref_age_sec * 1000)
        line = (
            f"{m} ↔ {info.bn}: 板 {'OK' if b.ok else 'なし'} (買い {len(b.bids)} 段 / 売り {len(b.asks)} 段、最良 {b.best_bid()} / {b.best_ask()})、"
            f"マーク {md.marks.get(m)}、funding index {md.pdx_funding_index.get(m)}、Binance の最後の約定 {md.bn_last.get(info.bn, (0, None))[1]}"
        )
        q = md.bn_quote(info.bn)
        line += f"、Binance の最良気配 {q.bid if q else None} / {q.ask if q else None}"
        _log(line)
        if not b.ok or ref is None or q is None:
            ok = False
            continue
        orders = [o for o in eng.broker.open_orders() if o["market"] == m]
        desc = ", ".join(f"{o['role']} {o['price']:g} × {o['qty']:g} (先客 {o['ahead']:g})" if o["ahead"] is not None else f"{o['role']} {o['price']:g} × {o['qty']:g} (先客不明)" for o in orders)
        _log(f"  基準 {ref:g} → 置いた指値 (paper): {desc or 'なし'}  値幅制限 ±{info.band}")
        if not orders:
            ok = False
    _log("確認: 通った" if ok else "確認: 通らなかった")
    return 0 if ok else 1


async def cmd_run(cfg: Config, state_path: str, metrics_port: int) -> int:
    store = StateStore(state_path)
    store.lock()
    md, sched = MarketData(), Scheduler(now_ms())
    broker = make_broker(cfg, md, sched)
    holder: dict = {}

    def save() -> None:
        store.save(holder["eng"].snapshot())

    eng = Engine(
        cfg, md, broker, sched, on_change=save, on_episode=store.append_episode, on_fill_log=store.append_fill, log=_log,
        on_gap=store.append_gap, written_ids=store.episode_ids(),
    )
    holder["eng"] = eng
    eng.history.extend(read_episodes(store))
    rest = Rest()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    while True:
        try:
            infos, miss, summary, premium = await load_universe(rest, cfg)
            break
        except Exception as e:  # noqa: BLE001
            _log(f"銘柄一覧が取れない。60 秒後にやり直す: {type(e).__name__}: {e}")
            try:
                await asyncio.wait_for(stop.wait(), 60)
                return 0
            except asyncio.TimeoutError:
                pass
    eng.set_markets(infos)
    _apply_marks(md, summary)
    sched.now = now_ms()
    eng.restore(store.load())
    eng.set_markets(infos)
    eng.on_bn_premium(premium, now_ms())
    for m in eng.check_ratios():
        _log(f"{m}: Binance と値段が合わない (別物) ので外す")
    if eng.episodes:
        _log(f"続きから: 閉じていない取得 {', '.join(f'{m} {ep.pdx_pos:g}' for m, ep in eng.episodes.items())}")
    # 上場廃止の銘柄を購読すると必ず失敗し、いつまでも「全部はつながっていない」(停止中) になる
    markets = sorted(set(eng.markets) - eng.gone)
    symbols = sorted({info.bn for info in eng.markets.values()})
    if eng.gone:
        _log(f"一覧から消えた銘柄を持っている (閉じられない。評価から外す): {' '.join(sorted(eng.gone))}")
    pdx, bn = _wire(eng, md, markets, symbols)
    feeds: list[FeedStatus] = [c.status for c in pdx + bn]
    tasks = [asyncio.create_task(c.run(stop)) for c in pdx + bn]
    server = None
    if metrics_port:
        server = await serve(metrics_port, lambda: metrics.render(eng, feeds))
        _log(f"数字を http://127.0.0.1:{metrics_port}/metrics に出す")
    eng.start(now_ms())
    save()
    _log(f"{cfg.mode} で始めた: {len(markets)} 銘柄、片側 {cfg.order_usd:g} USD、±{cfg.gap_pct:.1%}、{cfg.grid_sec:g} 秒ごと → {store.path}")

    async def slow() -> None:
        last_prem = last_uni = last_sum = time.time()
        while not stop.is_set():
            t = time.time()
            rows = uni = None
            try:  # 通信だけ。REST が駄目でも WebSocket の分は続ける (戦略の側の例外は隠さない)
                if t - last_prem >= PREMIUM_EVERY_SEC:
                    last_prem = t
                    rows = await rest.bn_premium()
                if t - last_uni >= UNIVERSE_EVERY_SEC:
                    last_uni = t
                    uni = (await rest.pdx_markets(), await rest.bn_exchange_info())
            except Exception as e:  # noqa: BLE001
                eng.counters.add("rest_errors")
                _log(f"REST: {type(e).__name__}: {e}")
            if rows is not None:
                t_now = now_ms()
                eng.advance(t_now)
                eng.on_bn_premium(rows, t_now)
                for m in eng.check_ratios():
                    _log(f"{m}: Binance と値段が合わない (別物) ので外す")
            if uni is not None:
                new, _ = map_universe(uni[0], uni[1], cfg.markets)
                known = set(markets)
                eng.set_markets([i for i in new if i.pdx in known])
                added = sorted({i.pdx for i in new} - known)
                if added:
                    _log(f"新しい銘柄 (再起動で足す): {' '.join(added)}")
            if t - last_sum >= SUMMARY_EVERY_SEC:
                last_sum = t
                c = {**eng.counters.c, **{f"b.{k}": v for k, v in broker.counters.c.items()}}
                _log(
                    f"状況: 指値 {len(broker.open_orders())}、閉じていない {len(eng.episodes)} (額 {eng.open_usd():,.0f})、通算 {eng.totals.episodes} 件 "
                    f"{eng.totals.pnl:+,.2f} USD、つながっている {sum(f.connected for f in feeds)}/{len(feeds)}、"
                    f"約定 {c.get('pdx_trades', 0)}、板の欠け {c.get('book_seq_gaps', 0)}"
                )
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except asyncio.TimeoutError:
                pass

    slow_task = asyncio.create_task(slow())
    code = 0
    try:
        while not stop.is_set():
            eng.advance(now_ms())
            # 受信の task が死んだら (処理の例外・つなぎ直せない)、黙って続けずにプロセスを落とす
            for task in [slow_task, *tasks]:
                if task.done():
                    exc = task.exception() if not task.cancelled() else None
                    _log(f"受信が止まった: {type(exc).__name__ if exc else 'cancelled'}: {exc}。状態を書いて止める")
                    code = 1
                    stop.set()
                    break
            try:
                await asyncio.wait_for(stop.wait(), 0.05)
            except asyncio.TimeoutError:
                pass
    finally:
        stop.set()
        await asyncio.gather(slow_task, *tasks, return_exceptions=True)
        save()
        if server is not None:
            server.close()
        _log("止めた (paper の指値は消えた。持ち高と損益は状態に残っていて、次の起動で続きから)")
    return code


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tbf.pdxgap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "run", "report", "config"])
    ap.add_argument("--config", default=os.environ.get("PDXGAP_CONFIG", "pdxgap.toml"))
    ap.add_argument("--state", default=os.environ.get("PDXGAP_STATE", "data/pdxgap/state.json"))
    ap.add_argument("--hours", type=float, default=0, help="report の期間 (0 = 全部)")
    ap.add_argument("--seconds", type=float, default=30, help="check で WebSocket を読む秒数")
    ap.add_argument("--metrics-port", type=int, default=int(os.environ.get("PDXGAP_METRICS_PORT") or 0))
    a = ap.parse_args(argv)

    if a.command == "report":
        print(build_report(StateStore(a.state), a.hours))
        return 0
    try:
        cfg = load_config(a.config)
        check_mode(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"{a.config}: {e}", file=sys.stderr)
        return 2
    if a.command == "config":
        print(f"{a.config}: OK (mode {cfg.mode}、片側 {cfg.order_usd:g} USD、±{cfg.gap_pct:.1%})")
        return 0
    if a.command == "check":
        return await cmd_check(cfg, a.seconds)
    return await cmd_run(cfg, a.state, a.metrics_port)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
