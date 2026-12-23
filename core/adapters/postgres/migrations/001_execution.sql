CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dest TEXT NOT NULL,
    payload TEXT NOT NULL,
    root_job_id TEXT,
    source_job_id TEXT,
    operation_key TEXT,
    acked BOOLEAN NOT NULL DEFAULT FALSE
);
ALTER TABLE inbox ADD COLUMN IF NOT EXISTS root_job_id TEXT,
                  ADD COLUMN IF NOT EXISTS source_job_id TEXT,
                  ADD COLUMN IF NOT EXISTS operation_key TEXT,
                  ADD COLUMN IF NOT EXISTS acked BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS ix_inbox_dest ON inbox(dest);
CREATE UNIQUE INDEX IF NOT EXISTS ix_inbox_operation ON inbox(root_job_id, operation_key);
CREATE INDEX IF NOT EXISTS ix_inbox_source ON inbox(source_job_id);

CREATE TABLE IF NOT EXISTS jobs (
    ordinal BIGINT GENERATED ALWAYS AS IDENTITY,
    job_id TEXT PRIMARY KEY,
    root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    conversation_id TEXT NOT NULL,
    actor_session_key TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    turn_id TEXT NOT NULL,
    input_json TEXT NOT NULL,
    inbox_seq BIGINT UNIQUE REFERENCES inbox(seq),
    request_id TEXT,
    reply_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    input_bound BOOLEAN NOT NULL DEFAULT FALSE,
    retryable BOOLEAN NOT NULL DEFAULT FALSE,
    last_error TEXT,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    effect_committed BOOLEAN NOT NULL DEFAULT FALSE,
    owner_id TEXT,
    lease_until DOUBLE PRECISION,
    resume_kind TEXT,
    UNIQUE (conversation_id, kind, request_id)
);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS resume_kind TEXT;
CREATE INDEX IF NOT EXISTS ix_jobs_root ON jobs(root_job_id, status);
CREATE INDEX IF NOT EXISTS ix_roots_by_session ON jobs(conversation_id, ordinal DESC) WHERE kind = 'root';
CREATE INDEX IF NOT EXISTS ix_jobs_actor ON jobs(actor_session_key, status);
CREATE INDEX IF NOT EXISTS ix_jobs_lease ON jobs(status, lease_until);
CREATE INDEX IF NOT EXISTS ix_active_by_session ON jobs(conversation_id, kind)
    WHERE status NOT IN ('cancelled', 'failed', 'interrupted', 'succeeded');

CREATE TABLE IF NOT EXISTS interactions (
    ordinal BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    conversation_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('approval','clarification')),
    reply_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    request_json TEXT NOT NULL,
    response_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','resolved','cancelled')),
    request_id TEXT,
    paused_turn_id TEXT NOT NULL,
    turn_id TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TIMESTAMPTZ,
    effect_started_at TIMESTAMPTZ,
    effect_committed_at TIMESTAMPTZ,
    effect_output TEXT,
    UNIQUE (conversation_id, reply_id, tool_call_id),
    UNIQUE (conversation_id, kind, request_id)
);
ALTER TABLE interactions ADD COLUMN IF NOT EXISTS effect_output TEXT;
CREATE INDEX IF NOT EXISTS ix_interactions_job ON interactions(job_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_one_pending ON interactions(job_id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS team_roles (
    role_id TEXT PRIMARY KEY, address TEXT NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS team_role_names (
    name TEXT PRIMARY KEY, role_id TEXT NOT NULL REFERENCES team_roles(role_id)
);

CREATE TABLE IF NOT EXISTS execution_plans (
    root_job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
    snapshot TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_events (
    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    root_job_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    timestamp DOUBLE PRECISION NOT NULL,
    actor TEXT NOT NULL,
    step_id TEXT,
    kind TEXT NOT NULL,
    name TEXT,
    content TEXT NOT NULL,
    event_key TEXT NOT NULL,
    UNIQUE(root_job_id, event_key)
);
ALTER TABLE execution_events ADD COLUMN IF NOT EXISTS trace JSONB;
CREATE INDEX IF NOT EXISTS ix_execution_events_root ON execution_events(root_job_id, seq);

CREATE TABLE IF NOT EXISTS assistance_requests (
    root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    requester_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    requester_role_id TEXT NOT NULL,
    target_role_id TEXT NOT NULL,
    reply_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    arguments TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    paused_turn_id TEXT PRIMARY KEY,
    helper_job_id TEXT REFERENCES jobs(job_id),
    deadline DOUBLE PRECISION,
    status TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting','resolved','cancelled')),
    resume_turn_id TEXT UNIQUE,
    result_json TEXT,
    UNIQUE (requester_job_id, reply_id, tool_call_id)
);
CREATE INDEX IF NOT EXISTS ix_assistance_root ON assistance_requests(root_job_id);
CREATE INDEX IF NOT EXISTS ix_assistance_pending ON assistance_requests(helper_job_id)
    WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS ix_assistance_deadline ON assistance_requests(deadline)
    WHERE status = 'waiting';
