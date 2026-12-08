-- 停止中の bot を自動で再開する時刻 (ms)。NULL = 人間が再開するまで止まったまま
ALTER TABLE bot_state ADD COLUMN resume_at INTEGER;
-- 人間が最後に再開してから、自動で再開した回数
ALTER TABLE bot_state ADD COLUMN auto_resumes INTEGER NOT NULL DEFAULT 0;
