-- 老状态保留 NULL 标记，按会话在首次查看或保存时补全投影。
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS view_context_count INTEGER,
                     ADD COLUMN IF NOT EXISTS view_anchor TEXT,
                     ADD COLUMN IF NOT EXISTS pending_state_json TEXT;
CREATE TABLE IF NOT EXISTS session_messages (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    seq BIGINT NOT NULL,
    context_index INTEGER NOT NULL,
    message_json TEXT NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_session_messages_context ON session_messages(session_id, context_index);
