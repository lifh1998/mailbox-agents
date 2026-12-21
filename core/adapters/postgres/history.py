"""PostgreSQL 事件写入和历史查询。"""

from time import time

from core.adapters.history import ExecutionHistory
from core.domain.jobs import Job
from core.schemas import ExecutionEvent

from .database import Connection


class PostgreSQLHistory(ExecutionHistory):
    """写入方持有任务租约或受理事务。序号供同一任务增量翻页。"""

    def __init__(self, db: Connection):
        self._db = db
        db.execute("""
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
            CREATE INDEX IF NOT EXISTS ix_execution_events_root ON execution_events(root_job_id, seq);
        """)

    def _append(
        self, job: Job, kind: str, content: str, *,
        actor: str, name: str | None, step_id: str | None, key: str,
    ) -> None:
        self._db.execute(
            """INSERT INTO execution_events
               (root_job_id, job_id, timestamp, actor, step_id, kind, name, content, event_key)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT(root_job_id, event_key) DO NOTHING""",
            (job.root_job_id, job.job_id, time(), actor, step_id, kind, name, content, key),
        )

    def report_ids(self, conversation: str) -> set[str]:
        return {
            row["id"] for row in self._db.execute(
                """SELECT payload::json ->> 'id' AS id FROM inbox
                   WHERE dest = %s AND operation_key LIKE 'report:%%' AND acked = TRUE""", (conversation,),
            )
        }

    def events(self, root_id: str, after: int, limit: int) -> list[ExecutionEvent]:
        return [
            ExecutionEvent(**dict(row)) for row in self._db.execute(
                """SELECT seq, job_id, timestamp, actor, step_id, kind, name, content
                   FROM execution_events WHERE root_job_id = %s AND seq > %s ORDER BY seq LIMIT %s""",
                (root_id, after, limit),
            )
        ]
