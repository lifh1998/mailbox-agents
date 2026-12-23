CREATE INDEX IF NOT EXISTS ix_jobs_queued_ordinal ON jobs(ordinal)
    WHERE status='queued' AND kind != 'root';
CREATE INDEX IF NOT EXISTS ix_inbox_legacy ON inbox(seq) WHERE root_job_id IS NULL;
