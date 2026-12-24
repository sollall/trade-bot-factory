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
CREATE TABLE IF NOT EXISTS routes(route TEXT PRIMARY KEY, body TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS status(route TEXT PRIMARY KEY, ts INTEGER, has_ref INTEGER, has_quote INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS polls(chain TEXT, hour INTEGER, ok INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, last_error TEXT, PRIMARY KEY(chain, hour)) WITHOUT ROWID;
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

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
