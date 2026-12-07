-- 外から届いた通知 (POST /api/signals/<bot id>)。届いた順に貯め、次に戦略が動く回で渡す
CREATE TABLE signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bot_id TEXT NOT NULL,
  -- 受け取った時刻 (ms)
  time INTEGER NOT NULL,
  -- 通貨名に直したもの (大文字。例 DOGE)
  symbol TEXT NOT NULL,
  -- 届いた本文 (JSON)
  payload TEXT NOT NULL DEFAULT '{}',
  -- 戦略に渡した時刻 (ms)。NULL = まだ渡していない
  consumed_at INTEGER
);
CREATE INDEX signals_pending ON signals (bot_id, consumed_at);
