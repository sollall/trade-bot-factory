"""VPS 用の入口 (python -m tbf.server): migration の適用、HTTP の橋渡し、cron の代わり、起動前のチェック"""

import asyncio
import json
from pathlib import Path

import pytest

from tbf import Bot, Risk
from tbf.server.__main__ import MINUTE_CRON, daily_due, fire, git_head, handle_conn, leftover_errors, live_errors, migrate, open_db
from tbf.worker.app import DAILY_CRON, App, Settings
from tbf.worker.db import SqliteDB

ROOT = Path(__file__).resolve().parent.parent


def bot(id="up", **kw):
    return Bot(id=id, symbol="BTCUSDT", timeframe="1h", lookback=10, capital=1000, risk=Risk(max_drawdown=0.2), strategy=lambda ctx: 1, **kw)


def make_app(bots=(), **settings):
    db = SqliteDB()
    migrate(db)
    return App(list(bots), Settings(mode="paper", **settings), db, http=None, markets={}, build="abc")


def test_migrate_applies_once_and_only_new_files(tmp_path):
    db = open_db(str(tmp_path / "bot.sqlite"))
    names = [f.name for f in sorted((ROOT / "migrations").glob("*.sql"))]
    assert migrate(db) == names
    assert migrate(db) == []
    assert [r["name"] for r in asyncio.run(db.query("SELECT name FROM tbf_migrations ORDER BY name"))] == names


def test_failed_migration_rolls_back_whole_file(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    (d / "0001_ok.sql").write_text("CREATE TABLE a (x INTEGER);")
    (d / "0002_bad.sql").write_text("CREATE TABLE b (x INTEGER);\nCREATE TABLE a (x INTEGER);")
    db = SqliteDB()
    with pytest.raises(Exception):
        migrate(db, d)
    tables = {r["name"] for r in asyncio.run(db.query("SELECT name FROM sqlite_master WHERE type='table'"))}
    assert "a" in tables and "b" not in tables
    (d / "0002_bad.sql").write_text("CREATE TABLE b (x INTEGER);")
    assert migrate(db, d) == ["0002_bad.sql"]


def test_git_head_reads_detached_and_branch(tmp_path):
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("a" * 40 + "\n")
    assert git_head(tmp_path) == "a" * 40
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
    assert git_head(tmp_path) == "b" * 40
    (git / "refs" / "heads" / "main").unlink()
    (git / "packed-refs").write_text("# pack-refs\n" + "c" * 40 + " refs/heads/main\n")
    assert git_head(tmp_path) == "c" * 40
    assert git_head(tmp_path / "nowhere") == "dev"


async def request(app, raw: bytes) -> tuple[int, dict, str]:
    server = await asyncio.start_server(lambda r, w: handle_conn(app, r, w), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(raw)
        await writer.drain()
        data = (await reader.read()).decode()
        writer.close()
    finally:
        server.close()
    head, _, body = data.partition("\r\n\r\n")
    lines = head.split("\r\n")
    return int(lines[0].split()[1]), dict(ln.split(": ", 1) for ln in lines[1:]), body


async def test_http_serves_app_and_passes_auth():
    app = make_app(admin_token="s3cret")
    status, headers, body = await request(app, b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
    assert status == 503 and json.loads(body)["build"] == "abc"  # まだ tick していない
    assert int(headers["Content-Length"]) == len(body.encode())

    status, _, _ = await request(app, b"GET /api/events HTTP/1.1\r\nHost: x\r\n\r\n")
    assert status == 401
    status, _, body = await request(app, b"GET /api/events HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer s3cret\r\n\r\n")
    assert status == 200 and json.loads(body) == []
    # 本文つきの POST も読み捨てて応答する
    status, _, _ = await request(app, b"POST /api/nope?token=s3cret HTTP/1.1\r\nContent-Length: 3\r\n\r\nabc")
    assert status == 404


async def test_http_bad_request_and_handler_error():
    app = make_app()
    status, _, _ = await request(app, b"garbage\r\n\r\n")
    assert status == 400

    async def boom(*a, **k):
        raise RuntimeError("x")

    app.handle = boom
    status, _, body = await request(app, b"GET / HTTP/1.1\r\n\r\n")
    assert status == 500 and "x" not in body


async def test_fire_records_heartbeat_and_survives_errors():
    app = make_app()
    await fire(app, 1_800_000_000_000, MINUTE_CRON)
    hb = await app.store.heartbeat()
    assert hb["time"] == 1_800_000_000_000 and hb["build"] == "abc"

    calls = []

    async def boom(cron, now):
        calls.append(cron)
        raise RuntimeError("x")

    app.scheduled = boom
    await fire(app, 0, DAILY_CRON)  # 例外を外に出さない (ループを止めない)
    assert calls == [DAILY_CRON]


def test_daily_due_once_per_day_after_0005():
    day = 20_000
    t0 = day * 86_400
    assert not daily_due(t0 + 4 * 60, day - 1)   # 00:04 はまだ
    assert daily_due(t0 + 5 * 60, day - 1)       # 00:05
    assert daily_due(t0 + 3 * 3600, day - 1)     # tick が長引いて遅れても、その日のうちに出す
    assert not daily_due(t0 + 3 * 3600, day)     # 出した日はもう出さない


def test_live_errors_blocks_unsupported_venue():
    from tbf import perp, spot

    ok = bot("ok")
    ng = Bot(id="ng", instruments={"spot": spot("ETHUSDT"), "perp": perp("ETH")}, timeframe="1h", lookback=10, capital=1000, leverage=2, strategy=lambda ctx: None)
    assert live_errors([ok]) == []
    assert len(live_errors([ok, ng])) == 1 and "perp" in live_errors([ok, ng])[0]


def test_leftover_errors_finds_positions_of_removed_bots(tmp_path):
    path = str(tmp_path / "bot.sqlite")
    assert leftover_errors("live", [], path, set()) == []  # DB がまだ無い (初回)
    db = open_db(path)
    migrate(db)
    db.conn.execute(
        "INSERT INTO bot_state (bot_id, cash, qty, peak_equity, day_start_equity, updated_at) VALUES ('gone', 0, 0.5, 1000, 1000, 0)"
    )
    db.conn.commit()
    db.conn.close()
    errs = leftover_errors("live", [bot("up")], path, set())
    assert len(errs) == 1 and "gone" in errs[0]
    assert leftover_errors("live", [bot("up")], path, {"gone"}) == []
    assert leftover_errors("live", [bot("gone")], path, set()) == []
