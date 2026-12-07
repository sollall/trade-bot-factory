"""
常時起動サーバー (VPS) で bot を動かす入口。DB は sqlite ファイル、毎分のループで tick を回し、
小さな HTTP サーバーでダッシュボードと API を出す。中身は tbf.worker.app.App。
毎分の tick のほかに 2 つのループがある:
  - 高頻度 bot (Bot.interval) を N 秒ごとに動かすループ (run_fast)
  - SIGHUP で bots/ を読み直す (run_reload)。tbf/ などの変更は拾わないので、そちらは再起動する

  python -m tbf.server check --mode paper [--db bot.sqlite] [--net]   bot の読み込み・持ち高の取り残し・(--net) 外への到達
  python -m tbf.server run   --mode paper --db bot.sqlite             起動 (未適用の migration を当ててから動く)

環境変数: ADMIN_TOKEN, WEBHOOK_URL, BINANCE_API_KEY, ... (docs/vps.md)。
          HOST (既定 127.0.0.1) と PORT (既定 8787) はこのサーバーだけのもの。
設置は deploy/setup-bot-server.sh、手順は docs/vps.md。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time
import traceback
from pathlib import Path
from typing import Awaitable, Callable, Optional, Sequence

from tbf.core.bot import Bot
from tbf.http import UrllibHttp
from tbf.market import default_markets
from tbf.registry import ROOT, load_all, reload_all
from tbf.worker.app import DAILY_CRON, App, HttpResponse, Settings
from tbf.worker.brokers import LIVE_SUPPORTED
from tbf.worker.db import SqliteDB
from tbf.worker.ops import unknown_instruments, unmanaged_positions
from tbf.worker.runner import bots_for_mode

MINUTE_CRON = "* * * * *"
MIGRATIONS_DIR = ROOT / "migrations"
DAILY_MINUTE = 5  # 00:05 UTC (DAILY_CRON と同じ時刻)


def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def git_head(root: Path = ROOT) -> str:
    """動いているコミット (/healthz の build)。git コマンドは使わない
    (コードは root 所有で、実行ユーザーが git を叩くと所有者の違いで拒否される)"""
    git = root / ".git"
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head
        ref = head.split(None, 1)[1]
        if (git / ref).exists():
            return (git / ref).read_text().strip()
        for line in (git / "packed-refs").read_text().splitlines():
            sha, _, name = line.partition(" ")
            if name == ref:
                return sha
    except OSError:
        pass
    return "dev"


# ---- DB ----


def open_db(path: str) -> SqliteDB:
    db = SqliteDB(path)
    if path != ":memory:":
        # 動かしたまま sqlite3 コマンドで読んでもぶつからないようにする
        db.conn.execute("PRAGMA journal_mode=WAL")
        db.conn.execute("PRAGMA busy_timeout=5000")
    return db


def migrate(db: SqliteDB, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """未適用の migrations/*.sql を番号順に当てる。1 ファイルは全部通るか全部戻るか"""
    conn = db.conn
    conn.execute("CREATE TABLE IF NOT EXISTS tbf_migrations (name TEXT PRIMARY KEY, applied_at INTEGER NOT NULL)")
    conn.commit()
    done = {r[0] for r in conn.execute("SELECT name FROM tbf_migrations")}
    applied = []
    for f in sorted(directory.glob("*.sql")):
        if f.name in done:
            continue
        try:
            conn.executescript("BEGIN;\n" + f.read_text())
            conn.execute("INSERT INTO tbf_migrations (name, applied_at) VALUES (?, ?)", (f.name, int(time.time() * 1000)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        applied.append(f.name)
    return applied


# ---- 起動前のチェック ----


def live_errors(bots: Sequence[Bot]) -> list[str]:
    """scripts/check_bots.py と同じ歯止め: 本番発注に未対応の銘柄を live で動かさない"""
    return [
        f"bots/{b.id}: {alias} ({inst}) は本番発注に未対応のため live にできません"
        for b in bots
        for alias, inst in b.instruments.items()
        if (inst.venue, inst.kind) not in LIVE_SUPPORTED
    ]


def leftover_errors(mode: str, bots: Sequence[Bot], db_path: str, allow: set[str]) -> list[str]:
    """持ち高を残したまま bot を外さない"""
    if not Path(db_path).exists():
        return []
    db = SqliteDB(db_path)
    try:
        rows = [dict(r) for r in db.conn.execute("SELECT bot_id, portfolio, qty FROM bot_state")]
    except Exception:  # noqa: BLE001  まだ migration を当てていない DB
        return []
    finally:
        db.conn.close()
    left = unmanaged_positions(rows, [b.id for b in bots])
    lost = unknown_instruments(rows, bots)
    out = [f"[{mode}] {b} はデプロイから外れますが持ち高が残っています: {p}" for b, p in left.items() if b not in allow]
    out += [f"[{mode}] {b} の instruments から消える別名に持ち高が残っています: {p}" for b, p in lost.items() if b not in allow]
    return out


async def net_errors(mode: str, bots: Sequence[Bot], settings: Settings) -> list[str]:
    """このサーバーから価格の取得元 (live なら発注先も) に届くか。地域制限 (451) はここで分かる"""
    http = UrllibHttp(timeout=15)
    markets = default_markets(http, settings.coinbase_url, settings.hyperliquid_url)
    want: dict[str, set[str]] = {}
    for b in bots:
        for inst in b.instruments.values():
            want.setdefault(inst.price_venue, set()).add(inst.price_symbol)
    errors = []
    for venue, symbols in sorted(want.items()):
        try:
            got = await markets[venue].prices(sorted(symbols))
            missing = sorted(s for s in symbols if not got.get(s))
            if missing:
                errors.append(f"{venue}: 価格が取れない銘柄があります: {', '.join(missing)}")
            else:
                print(f"ok: {venue} の価格 ({len(symbols)} 銘柄)")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{venue}: 価格の取得に失敗: {type(e).__name__}: {e}")
    if mode == "live":
        try:
            status, text = await http.request("GET", settings.binance_api_url.rstrip("/") + "/api/v3/time")
            if status == 200:
                print("ok: Binance の発注 API に届きます")
            else:
                errors.append(f"Binance の発注 API が {status} を返しました (451 / 403 は地域・IP の制限): {text[:200]}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"Binance の発注 API に届きません: {type(e).__name__}: {e}")
    return errors


# ---- cron の代わり ----


async def fire(app: App, scheduled_ms: int, cron: str) -> None:
    """1 回分。落ちてもループは止めない (次の分にまた動く)"""
    try:
        await app.scheduled(cron, scheduled_ms)
    except Exception:  # noqa: BLE001
        _log(f"scheduled {cron!r} failed:\n{traceback.format_exc()}")


def daily_due(now_s: float, last_day: int) -> bool:
    """その日の 00:05 UTC を過ぎていて、まだ日次レポートを出していない"""
    return int(now_s) // 86_400 > last_day and int(now_s) % 86_400 >= DAILY_MINUTE * 60


async def run_schedule(app: App, stop: asyncio.Event, lock: Optional[asyncio.Lock] = None) -> None:
    """毎分 0 秒に tick、毎日 00:05 UTC に日次レポート。
    tick は重ねない: 1 分を超えたら、その間の分は飛ばす。停止の合図は tick の合間にだけ見るので、
    発注の途中で止まることはない。lock は高頻度の回・リロードと互いに割り込まないためのもの"""
    lock = lock or asyncio.Lock()
    now = time.time()
    # 起動した日のレポートは、00:05 を過ぎていたら出し直さない (再起動のたびに届くのを防ぐ)
    last_day = int(now) // 86_400 - (0 if int(now) % 86_400 >= DAILY_MINUTE * 60 else 1)
    while not stop.is_set():
        nxt = (int(time.time()) // 60 + 1) * 60
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.0, nxt - time.time()))
            return
        except asyncio.TimeoutError:
            pass
        async with lock:
            await fire(app, nxt * 1000, MINUTE_CRON)
            if daily_due(time.time(), last_day):
                last_day = int(time.time()) // 86_400
                await fire(app, nxt * 1000, DAILY_CRON)


# ---- 高頻度 bot (Bot.interval) のループ ----

# 高頻度 bot が無い (またはまだ先) のときに、bot の一覧を見直す間隔 (秒)。リロードで増える・変わることがある
FAST_IDLE_SEC = 5.0


def _interval_ms(bot: Bot) -> int:
    return max(1000, round((bot.interval or 1) * 1000))


def next_slot(now_ms: int, interval_ms: int) -> int:
    """now より後の、最初の予定時刻 (ms)。interval の倍数に揃える (再起動しても同じ刻みになる)"""
    return now_ms // interval_ms * interval_ms + interval_ms


def sync_slots(slots: dict[str, int], bots: Sequence[Bot], now_ms: int) -> dict[str, int]:
    """bot の一覧に合わせて「次の予定時刻」を作り直す。前からいる bot はそのまま、増えた bot は次の刻みから"""
    return {b.id: slots.get(b.id) or next_slot(now_ms, _interval_ms(b)) for b in bots}


def take_due(slots: dict[str, int], bots: Sequence[Bot], now_ms: int) -> list[tuple[int, list[Bot]]]:
    """期限の来た bot を、渡す予定時刻ごとにまとめる。[(予定時刻 ms, [bot, ...]), ...] (古い順)。
    渡す時刻は「いちばん最近の予定時刻」: 処理が長引いて何回か過ぎていたら、過ぎた回は飛ばして 1 回だけ動かす。
    bot ごとに自分の刻みの時刻を渡し、その時刻は回を追うごとに 1 秒以上進むので、同じ bot の発注 ID
    (秒単位) が重なることはない。slots は呼び出し側が、回が終わったあとの時刻で進める (next_slot)"""
    groups: dict[int, list[Bot]] = {}
    for b in bots:
        if b.id in slots and slots[b.id] <= now_ms:
            iv = _interval_ms(b)
            # max: リロードで interval が変わった直後でも、前の回より前の時刻を渡さない
            groups.setdefault(max(slots[b.id], now_ms // iv * iv), []).append(b)
    return sorted(groups.items())


async def fire_fast(app: App, slot_ms: int, due: Sequence[Bot]) -> None:
    """高頻度の 1 回分。落ちてもループは止めない (fire と同じ)"""
    try:
        await app.fast_scheduled(slot_ms, due)
    except Exception:  # noqa: BLE001
        _log(f"fast tick failed:\n{traceback.format_exc()}")


async def _wait_stop(stop: asyncio.Event, seconds: float) -> bool:
    """seconds 待つ。その間に停止の合図が来たら True"""
    try:
        await asyncio.wait_for(stop.wait(), timeout=max(0.0, seconds))
        return True
    except asyncio.TimeoutError:
        return False


async def run_fast(
    app: App, stop: asyncio.Event, lock: Optional[asyncio.Lock] = None, clock: Callable[[], float] = time.time
) -> None:
    """高頻度 bot を interval 秒ごとに動かす。回は重ねない (長引いたら、過ぎた回は飛ばす)。
    停止の合図は回の合間にだけ見る。毎分 tick・リロードとは lock で順番に動く (毎分 tick の間は待つ)"""
    lock = lock or asyncio.Lock()
    slots: dict[str, int] = {}
    while not stop.is_set():
        now_ms = int(clock() * 1000)
        slots = sync_slots(slots, app.fast_bots, now_ms)
        wait = (min(slots.values()) - now_ms) / 1000 if slots else FAST_IDLE_SEC
        if wait > 0:
            # 長く待つときも FAST_IDLE_SEC ごとに一覧を見直す (リロードで bot が増えた・interval が短くなった)
            if await _wait_stop(stop, min(wait, FAST_IDLE_SEC)):
                return
            continue
        async with lock:
            if stop.is_set():
                return
            # lock を待つ間にリロードで bot が変わっているかもしれないので、取り直してから決める
            now_ms = int(clock() * 1000)
            slots = sync_slots(slots, app.fast_bots, now_ms)
            groups = take_due(slots, app.fast_bots, now_ms)
            for slot_ms, due in groups:
                await fire_fast(app, slot_ms, due)
        after_ms = int(clock() * 1000)
        for _slot, due in groups:
            for b in due:
                slots[b.id] = next_slot(after_ms, _interval_ms(b))


# ---- 動かしたまま bots/ を読み直す (SIGHUP) ----


async def reload_bots(
    app: App,
    load: Callable[[], list[Bot]] = reload_all,
    head: Callable[[], str] = git_head,
) -> bool:
    """bots/ を読み直して差し替える。1 つでも読めない・live の歯止めに掛かるなら、古い bot のまま動き続ける。
    口座と strategy_state は DB にあるのでそのまま引き継がれる。
    ここでは持ち高の取り残しは見ない (更新のときは deploy/setup-bot-server.sh が先に check で見ている)"""
    now, mode = app.clock(), app.settings.mode
    try:
        bots = load()
        errors = live_errors(bots_for_mode(bots, mode)) if mode == "live" else []
        if errors:
            raise ValueError("; ".join(errors))
    except Exception as e:  # noqa: BLE001
        msg = f"reload failed (古い bot のまま動きます): {type(e).__name__}: {e}"
        _log(f"{msg}\n{traceback.format_exc()}")
        await app.store.add_event(None, "error", msg, now)
        await app.runtime(now).notifier.send(f":warning: {msg}")
        return False
    build = head()
    app.replace_bots(bots, build)
    msg = f"reloaded: build {build[:12]} / {len(app.bots)} bot(s)"
    _log(msg)
    await app.store.add_event(None, "info", msg, now)
    return True


async def run_reload(
    app: App,
    stop: asyncio.Event,
    hup: asyncio.Event,
    lock: asyncio.Lock,
    reload: Callable[[App], Awaitable[bool]] = reload_bots,
) -> None:
    """SIGHUP (hup) が来るたびに、tick の合間 (lock) で読み直す。落ちてもループは止めない"""
    stopped = asyncio.ensure_future(stop.wait())
    try:
        while not stop.is_set():
            asked = asyncio.ensure_future(hup.wait())
            await asyncio.wait([stopped, asked], return_when=asyncio.FIRST_COMPLETED)
            if not asked.done():
                asked.cancel()
                return
            hup.clear()
            async with lock:
                try:
                    await reload(app)
                except Exception:  # noqa: BLE001
                    _log(f"reload failed:\n{traceback.format_exc()}")
    finally:
        stopped.cancel()


# ---- HTTP ----

_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 500: "Internal Server Error", 503: "Service Unavailable"}


async def handle_conn(app: App, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """1 接続 1 リクエスト。本文を使うのは通知の受け口 (POST /api/signals/<bot id>) だけ。大きすぎる本文は断る"""
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _version = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ":" in ln)}
            length = int(headers.get("content-length") or 0)
            if length < 0 or length > 65_536:
                raise ValueError("body too large")
            raw = await asyncio.wait_for(reader.readexactly(length), timeout=10) if length > 0 else b""
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ValueError):
            res = HttpResponse(400, "bad request", "text/plain")
        else:
            try:
                res = await app.handle(method, target, headers, body=raw.decode("utf-8", errors="replace"))
            except Exception:  # noqa: BLE001
                _log(f"{method} {target.split('?')[0]} failed:\n{traceback.format_exc()}")
                res = HttpResponse(500, "internal error", "text/plain")
        body = res.body.encode()
        writer.write(
            f"HTTP/1.1 {res.status} {_REASONS.get(res.status, 'OK')}\r\n"
            f"Content-Type: {res.content_type}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


# ---- コマンド ----


def make_settings(mode: str) -> Settings:
    return Settings.from_env(lambda k: mode if k == "MODE" else (os.environ.get(k) or None))


async def cmd_check(mode: str, db_path: Optional[str], allow: set[str], net: bool) -> int:
    bots = bots_for_mode(load_all(), mode)
    print(f"[{mode}] {len(bots)} bot(s): {', '.join(b.id for b in bots) or '(none)'}")
    errors = live_errors(bots) if mode == "live" else []
    leftovers = leftover_errors(mode, bots, db_path, allow) if db_path else []
    if net:
        errors += await net_errors(mode, bots, make_settings(mode))
    for e in errors:
        print("error: " + e)
    # paper の取り残しは警告だけ
    for e in leftovers:
        print(("error: " if mode == "live" else "warning: ") + e)
    if leftovers:
        print("先に今動いている版で手仕舞ってください (docs/vps.md)。取引所側で処理済みなら --allow <bot id> で通せます")
    return 1 if errors or (leftovers and mode == "live") else 0


async def cmd_run(mode: str, db_path: str, host: str, port: int) -> int:
    bots = load_all()
    if mode == "live":
        errors = live_errors(bots_for_mode(bots, mode))
        if errors:
            print("\n".join(errors))
            return 1
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    db = open_db(db_path)
    for name in migrate(db):
        _log(f"migration applied: {name}")
    build = git_head()
    app = App(bots, make_settings(mode), db, UrllibHttp(), build=build)

    stop = asyncio.Event()
    hup = asyncio.Event()
    # 毎分の 1 回・高頻度の 1 回・リロードは、互いの途中に割り込まない
    lock = asyncio.Lock()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    # ハンドラは合図を立てるだけ。読み直しは run_reload が tick の合間に行う
    loop.add_signal_handler(signal.SIGHUP, hup.set)
    server = await asyncio.start_server(lambda r, w: handle_conn(app, r, w), host, port)
    _log(f"[{mode}] build {build[:12]} / {len(app.bots)} bot(s) ({len(app.fast_bots)} 高頻度) / db {db_path} / http://{host}:{port}")

    async def until_done(coro: Awaitable[None]) -> None:
        # どれかが落ちたら、残りも回の合間で終わらせる (発注の途中で打ち切らない)
        try:
            await coro
        finally:
            stop.set()

    try:
        results = await asyncio.gather(
            until_done(run_schedule(app, stop, lock)),
            until_done(run_fast(app, stop, lock)),
            until_done(run_reload(app, stop, hup, lock)),
            return_exceptions=True,
        )
    finally:
        server.close()
        db.conn.close()
    for r in results:
        if isinstance(r, BaseException):
            raise r
    _log("stopped")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tbf.server")
    ap.add_argument("command", choices=["check", "run"])
    ap.add_argument("--mode", required=True, choices=["paper", "live"])
    ap.add_argument("--db", help="sqlite ファイル (run では必須)")
    ap.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8787))
    ap.add_argument("--allow", default="", help="check: 持ち高が残っていても通す bot id (カンマ区切り)")
    ap.add_argument("--net", action="store_true", help="check: 価格の取得元と発注先に届くかも確かめる")
    a = ap.parse_args(argv)
    if a.command == "check":
        allow = {x.strip() for x in a.allow.split(",") if x.strip()}
        return asyncio.run(cmd_check(a.mode, a.db, allow, a.net))
    if not a.db:
        ap.error("run には --db が必要です")
    return asyncio.run(cmd_run(a.mode, a.db, a.host, a.port))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
