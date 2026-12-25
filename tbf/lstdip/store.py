"""SQLite への記録。建玉と基準の値段もここに置くので、再起動しても続きから動く"""

from __future__ import annotations

import sqlite3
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
CREATE TABLE IF NOT EXISTS polls(chain TEXT, hour INTEGER, ok INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, last_error TEXT, PRIMARY KEY(chain, hour)) WITHOUT ROWID;
"""

# 後から足した列。すでにある DB には起動時に足す (消さない・名前を変えない)
# rules: 売買の決まりの版 (空 = 2026-12-25 までの、買ったプールだけで売る決まり)
# sold_pool: 売ったプール / own_out: 買ったプールで売った場合の量 / fair: 買った時の発行元の価値
# spot_pnl_usd: ETH・BTC の値動きも入れた損益 / usd_now: 最後に見たドル価格
ADDED = {"trades": {"rules": "INTEGER", "sold_pool": "TEXT", "own_out": "REAL", "fair": "REAL", "spot_pnl_usd": "REAL", "usd_now": "REAL"}}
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
