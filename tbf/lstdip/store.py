"""SQLite への記録。建玉と基準の値段もここに置くので、再起動しても続きから動く"""

from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices(route TEXT, ts INTEGER, price REAL, PRIMARY KEY(route, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY, route TEXT, size INTEGER, ts INTEGER, ref REAL, spot_disc REAL,
  first_disc REAL, fill_ts INTEGER, fill_disc REAL, result TEXT);
CREATE TABLE IF NOT EXISTS gaps(route TEXT, size INTEGER, ts INTEGER, spot_disc REAL, full_disc REAL, PRIMARY KEY(route, size, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, route TEXT, size INTEGER, open_ts INTEGER, ref REAL, paid REAL, got REAL, usd REAL,
  disc REAL, exit_now REAL, open_gas_usd REAL, close_ts INTEGER, sold REAL, best_other REAL, close_gas_usd REAL, pnl_usd REAL, reason TEXT, last_mark REAL);
CREATE TABLE IF NOT EXISTS filled(route TEXT, day INTEGER, n INTEGER, PRIMARY KEY(route, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sizes(route TEXT, size INTEGER, day INTEGER, loss REAL, PRIMARY KEY(route, size, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS routes(route TEXT PRIMARY KEY, body TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS excluded(route TEXT, size INTEGER, PRIMARY KEY(route, size)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS status(route TEXT PRIMARY KEY, ts INTEGER, has_ref INTEGER, has_quote INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS account(chain TEXT PRIMARY KEY, started_ts INTEGER, capital REAL, peak REAL, max_dd REAL, equity REAL, updated_ts INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS polls(chain TEXT, hour INTEGER, ok INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, last_error TEXT, PRIMARY KEY(chain, hour)) WITHOUT ROWID;
"""

# 後から足した列。すでにある DB には起動時に足す (消さない・名前を変えない)
# rules: 売買の決まりの版 (空 = 2026-12-25 までの、買ったプールだけで売る決まり)
# sold_pool: 売ったプール / own_out: 買ったプールで売った場合の量 / fair: 買った時の発行元の価値
# account_cost: paper 口座が取った売買だけに入る、両替の費用 (tbf/lstdip/account.py)
# spot_pnl_usd: ETH・BTC の値動きも入れた損益 / usd_now: 最後に見たドル価格
# account_result: 口座が選んだ合図だけに入る。予約中は pending、結果は open・missed・stale_usd など
ADDED = {
    "signals": {"account_result": "TEXT"},
    "trades": {
        "rules": "INTEGER", "sold_pool": "TEXT", "own_out": "REAL", "fair": "REAL",
        "spot_pnl_usd": "REAL", "usd_now": "REAL", "account_cost": "REAL",
        # 検算用。売買時点の Ethereum ブロックの時刻・ドル価格・その価格で換算したガス代
        "fx_open_ts": "INTEGER", "fx_open_usd": "REAL", "fx_open_gas": "REAL",
        "fx_close_ts": "INTEGER", "fx_close_usd": "REAL", "fx_close_gas": "REAL",
    },
}
RULES = 2


class Store:
    def __init__(self, path: str | Path) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        for table, cols in ADDED.items():
            for col, kind in cols.items():
                if col not in {x["name"] for x in self.rows(f"PRAGMA table_info({table})")}:
                    try:
                        self.run(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
                    except sqlite3.OperationalError as err:  # 別のスレッドか report が先に足した
                        if "duplicate column" not in str(err):
                            raise

    def run(self, sql: str, *args: Any) -> sqlite3.Cursor:
        with self.db:
            return self.db.execute(sql, args)

    def rows(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    def add_price(self, route: str, ts: int, price: float) -> None:
        self.run("INSERT OR REPLACE INTO prices VALUES (?,?,?)", route, ts, price)

    def poll(self, chain: str, ts: float, error: str | None = None) -> None:
        self.run("INSERT OR IGNORE INTO polls(chain, hour) VALUES (?,?)", chain, int(ts // 3600))
        col = "failed = failed + 1, last_error = ?" if error else "ok = ok + 1, last_error = COALESCE(?, last_error)"
        self.run(f"UPDATE polls SET {col} WHERE chain = ? AND hour = ?", error, chain, int(ts // 3600))


def adopt(old: str | Path, new: str | Path, chain: str) -> bool:
    """チェーンごとに分ける前の記録 old から、chain の分だけを new に写す。new がもうあれば何もしない。

    old は読むだけ (フォルダに書き込めなくてもよい)。まだ動いているプロセスがあると、その後の記録が抜けるので写さずに落ちる。
    途中で落ちても、作りかけは new の名前にならない
    """
    old, new = Path(old), Path(new)
    if new.exists() or not old.exists():
        return False
    lock = Path(f"{old}.lock")
    with open(lock if lock.exists() else old) as held:
        try:
            fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"{old} はまだ使われている。前の lstdip を止めてから動かす")
        with tempfile.TemporaryDirectory(dir=new.parent, prefix="adopt-") as d:
            tmp = Path(d) / "db"
            for end in ("", "-wal"):  # -wal には、まだ本体に入っていない記録が残っていることがある
                if Path(f"{old}{end}").exists():
                    shutil.copyfile(f"{old}{end}", f"{tmp}{end}")
            s = Store(tmp)
            with closing(s.db):
                if (bad := s.rows("PRAGMA quick_check")[0][0]) != "ok":
                    raise SystemExit(f"{old} が壊れている: {bad}")
                for (table,) in s.rows("SELECT name FROM sqlite_master WHERE type = 'table'"):
                    cols = {x["name"] for x in s.rows(f"PRAGMA table_info({table})")}
                    if "route" in cols:
                        s.run(f"DELETE FROM {table} WHERE substr(route, 1, ?) != ?", len(chain) + 1, chain + ":")
                    elif "chain" in cols:
                        s.run(f"DELETE FROM {table} WHERE chain != ?", chain)
                s.db.execute("VACUUM")
                s.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            os.replace(tmp, new)
    return True
