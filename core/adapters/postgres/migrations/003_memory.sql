CREATE TABLE IF NOT EXISTS memories (
    memory_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    category TEXT NOT NULL,
    importance DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION,
    source_root_id TEXT NOT NULL REFERENCES jobs(job_id),
    request_seq BIGINT NOT NULL,
    version INTEGER NOT NULL,
    explicit BOOLEAN NOT NULL,
    UNIQUE(user_id, role_id, key),
    UNIQUE(user_id, role_id, fingerprint)
);

CREATE INDEX IF NOT EXISTS ix_memories_owner
ON memories(user_id, role_id, updated_at DESC, memory_id);

CREATE TABLE IF NOT EXISTS memory_forgetting (
    user_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    topic_hash TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    through_seq BIGINT NOT NULL,
    PRIMARY KEY(user_id, role_id, topic_hash, content_hash)
);

CREATE TABLE IF NOT EXISTS memory_extractions (
    root_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
    user_id TEXT NOT NULL,
    request_seq BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    token TEXT,
    failure TEXT
);

CREATE INDEX IF NOT EXISTS ix_memory_due ON memory_extractions(available_at, request_seq)
WHERE status IN ('queued','leased');

CREATE TABLE IF NOT EXISTS memory_index_targets (target TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS memory_index_jobs (
    target TEXT NOT NULL REFERENCES memory_index_targets(target),
    memory_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    token TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at DOUBLE PRECISION DEFAULT 0,
    PRIMARY KEY (memory_id, version, target)
);
CREATE INDEX IF NOT EXISTS ix_memory_index_due
ON memory_index_jobs(target, available_at, memory_id, version)
WHERE available_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS memory_accesses (
    memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    root_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    accessed_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (memory_id, version, root_id)
);
CREATE INDEX IF NOT EXISTS ix_memory_access_recent
    ON memory_accesses(memory_id, version, accessed_at DESC);

CREATE TABLE IF NOT EXISTS memory_history (
    memory_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    root_id TEXT NOT NULL REFERENCES jobs(job_id),
    answer_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    part INTEGER NOT NULL,
    UNIQUE(root_id, part)
);
CREATE INDEX IF NOT EXISTS ix_history_owner
    ON memory_history(user_id, created_at DESC, root_id, part);
CREATE INDEX IF NOT EXISTS ix_history_expiry ON memory_history(expires_at);
CREATE TABLE IF NOT EXISTS expired_history_roots (
    root_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS memory_history_blocks (
    user_id TEXT NOT NULL,
    source_root_id TEXT NOT NULL,
    digest BYTEA NOT NULL,
    length INTEGER NOT NULL,
    through_seq BIGINT NOT NULL,
    PRIMARY KEY(user_id, source_root_id, digest)
);
