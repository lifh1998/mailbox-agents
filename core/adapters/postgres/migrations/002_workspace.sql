CREATE TABLE IF NOT EXISTS artifacts (
    ordinal BIGINT GENERATED ALWAYS AS IDENTITY,
    result_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    actor_session_key TEXT NOT NULL,
    root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    reply_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    size_bytes BIGINT NOT NULL,
    digest TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    user_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    original_mode TEXT NOT NULL,
    name TEXT NOT NULL,
    pinned BOOLEAN NOT NULL,
    accessed_at DOUBLE PRECISION NOT NULL,
    sources TEXT NOT NULL,
    UNIQUE(job_id, reply_id, call_id)
);
CREATE INDEX IF NOT EXISTS ix_artifact_session ON artifacts(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS ix_artifact_expiry ON artifacts(expires_at);
CREATE TABLE IF NOT EXISTS artifact_mail (
    result_id TEXT NOT NULL REFERENCES artifacts(result_id),
    inbox_seq BIGINT NOT NULL REFERENCES inbox(seq),
    PRIMARY KEY(result_id, inbox_seq)
);
CREATE TABLE IF NOT EXISTS artifact_usage (
    root_job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
    reads INTEGER NOT NULL
);

-- 最早版本没有 scope、kind 与归属列。先读取旧结构，再补列和在途引用。
DO $upgrade$
DECLARE
    old_kind boolean;
    old_owner boolean;
BEGIN
    SELECT NOT EXISTS (
        SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema()
        AND table_name='artifacts' AND column_name='kind'
    ) INTO old_kind;
    SELECT NOT EXISTS (
        SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema()
        AND table_name='artifacts' AND column_name='user_id'
    ) INTO old_owner;
    ALTER TABLE artifacts
        ADD COLUMN IF NOT EXISTS ordinal BIGINT GENERATED ALWAYS AS IDENTITY,
        ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'local-user',
        ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'agent',
        ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'tool',
        ADD COLUMN IF NOT EXISTS original_mode TEXT NOT NULL DEFAULT 'agent:tool',
        ADD COLUMN IF NOT EXISTS name TEXT NOT NULL DEFAULT 'result.txt',
        ADD COLUMN IF NOT EXISTS pinned BOOLEAN NOT NULL DEFAULT FALSE,
        ADD COLUMN IF NOT EXISTS accessed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS sources TEXT NOT NULL DEFAULT '[]';
    IF old_kind THEN
        UPDATE artifacts AS a SET kind='evidence', original_mode='agent:evidence'
        WHERE EXISTS (SELECT 1 FROM interactions AS i WHERE i.kind='approval'
            AND i.job_id=a.job_id AND i.reply_id=a.reply_id AND i.tool_call_id=a.call_id);
    END IF;
    CREATE TABLE IF NOT EXISTS artifact_refs (
        result_id TEXT NOT NULL REFERENCES artifacts(result_id),
        root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
        PRIMARY KEY(result_id, root_job_id)
    );
    IF old_owner THEN
        INSERT INTO artifact_refs (result_id, root_job_id)
        SELECT m.result_id, i.root_job_id FROM artifact_mail m JOIN inbox i ON m.inbox_seq=i.seq
        WHERE i.root_job_id IS NOT NULL ON CONFLICT DO NOTHING;
    END IF;
END
$upgrade$;

CREATE INDEX IF NOT EXISTS ix_artifacts_owner ON artifacts(user_id, created_at);
