"""SQLite 事件写入和历史查询。"""

import sqlite3
from time import time

from core.adapters.history import ExecutionHistory
from core.domain.jobs import Job
from core.schemas import ExecutionEvent


class SQLiteHistory(ExecutionHistory):
    """写入方持有任务租约或受理事务。序号供同一任务增量翻页。"""

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS execution_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                root_job_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                timestamp REAL NOT NULL,
                actor TEXT NOT NULL,
                step_id TEXT,
                kind TEXT NOT NULL,
                name TEXT,
                content TEXT NOT NULL,
                event_key TEXT NOT NULL,
                UNIQUE(root_job_id, event_key)
            );
            CREATE INDEX IF NOT EXISTS ix_execution_events_root ON execution_events(root_job_id, seq);
        """)

    def _append(
        self, job: Job, kind: str, content: str, *,
        actor: str, name: str | None, step_id: str | None, key: str,
    ) -> None:
        self._db.execute(
            """INSERT INTO execution_events
               (root_job_id, job_id, timestamp, actor, step_id, kind, name, content, event_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(root_job_id, event_key) DO NOTHING""",
            (job.root_job_id, job.job_id, time(), actor, step_id, kind, name, content, key),
        )

    def report_ids(self, conversation: str) -> set[str]:
        return {
            row[0] for row in self._db.execute(
                """SELECT json_extract(payload, '$.id') FROM inbox
                   WHERE dest = ? AND operation_key LIKE 'report:%' AND acked = 1""", (conversation,),
            )
        }

    def events(self, root_id: str, after: int, limit: int) -> list[ExecutionEvent]:
        return [
            ExecutionEvent(**dict(row)) for row in self._db.execute(
                """SELECT seq, job_id, timestamp, actor, step_id, kind, name, content
                   FROM execution_events WHERE root_job_id = ? AND seq > ? ORDER BY seq LIMIT ?""",
                (root_id, after, limit),
            )
        ]
