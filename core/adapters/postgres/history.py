"""PostgreSQL 事件写入和历史查询。"""

from time import time
from typing import Unpack

from psycopg.types.json import Jsonb

from core.adapters.history import ExecutionHistory
from core.domain.jobs import Job
from core.domain.tracing import SpanFields, job_span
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
            ALTER TABLE execution_events ADD COLUMN IF NOT EXISTS trace JSONB;
            CREATE INDEX IF NOT EXISTS ix_execution_events_root ON execution_events(root_job_id, seq);
        """)

    def contains(self, root_id: str, key: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM execution_events WHERE root_job_id=%s AND event_key=%s", (root_id, key),
        ).fetchone() is not None

    def started(self, job: Job) -> None:
        parent = job.payload.get("requester_job_id")
        if job.inbox_seq is not None:
            sender = self._db.execute(
                "SELECT source_job_id FROM inbox WHERE root_job_id=%s AND seq=%s",
                (job.root_job_id, job.inbox_seq),
            ).fetchone()
            if sender:
                parent = sender["source_job_id"]
        self.record(
            job, "start", f"第 {job.attempts} 次执行", name=job.kind, status="running",
            parent_span_id=job_span(parent or job.root_job_id),
        )
        if job.resuming or job.attempts > 1:
            reason = job.resume_kind or job.kind
            self.record(
                job, "resume", "重新领取未完成的工作" if job.attempts > 1 else "继续执行原分工",
                name="retry" if job.attempts > 1 else reason, status="running",
            )

    def elapsed(self, job: Job) -> float | None:
        # 执行项会在同一 job 上多次续接。只配对本轮、本次领取，排除等待审批的时间。
        row = self._db.execute(
            """SELECT timestamp FROM execution_events WHERE root_job_id=%s AND job_id=%s
               AND (kind='request' OR (kind='start' AND trace->>'turn_id'=%s AND trace->>'attempt'=%s))
               ORDER BY seq DESC LIMIT 1""",
            (job.root_job_id, job.job_id, job.turn_id, str(job.attempts)),
        ).fetchone()
        if row:
            duration = (time() - row["timestamp"]) * 1000
            if duration >= 0:
                return duration
        return None

    def received(self, job: Job, mail_ids: list[int]) -> None:
        """按实际绑定的信件建立多条上游关联，合并的信不会产生第二次执行。"""
        rows = self._db.execute(
            """SELECT seq, source_job_id, payload::json->>'source' AS sender FROM inbox
               WHERE root_job_id=%s AND dest=%s AND seq=ANY(%s) ORDER BY seq""",
            (job.root_job_id, job.actor_session_key, mail_ids),
        ).fetchall()
        senders = "、".join(row["sender"] or "未知角色" for row in rows)
        self.record(
            job, "mail_received", f"读取 {len(rows)} 封信件，来自{senders}。",
            key=f"received:{job.job_id}:{min(mail_ids)}", attributes={"count": len(rows)},
            links=[job_span(row["source_job_id"]) for row in rows if row["source_job_id"]],
        )

    def _append(
        self, job: Job, kind: str, content: str, *,
        actor: str, name: str | None, step_id: str | None, key: str, **span: Unpack[SpanFields],
    ) -> None:
        now = time()
        occurred = span.pop("timestamp", now)
        operation = job_span(job.job_id)
        span.setdefault("span_id", operation)
        if span["span_id"] != operation:
            span.setdefault("parent_span_id", operation)
        elif job.job_id != job.root_job_id:
            parent = job.payload.get("requester_job_id") or job.payload.get("source_job_id") or job.root_job_id
            span.setdefault("parent_span_id", job_span(parent))
        trace = dict(span, turn_id=job.turn_id, attempt=job.attempts, recorded_at=now)
        self._db.execute(
            """INSERT INTO execution_events
               (root_job_id, job_id, timestamp, actor, step_id, kind, name, content, event_key, trace)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT(root_job_id, event_key) DO NOTHING""",
            (job.root_job_id, job.job_id, occurred, actor, step_id, kind, name, content, key, Jsonb(trace)),
        )

    def report_ids(self, conversation: str) -> set[str]:
        return {
            row["id"] for row in self._db.execute(
                """SELECT payload::json ->> 'id' AS id FROM inbox
                   WHERE dest = %s AND operation_key LIKE 'report:%%' AND acked = TRUE""", (conversation,),
            )
        }

    def events(self, root_id: str, after: int, limit: int) -> list[ExecutionEvent]:
        rows = self._db.execute(
            """SELECT seq, job_id, timestamp, actor, step_id, kind, name, content, trace
               FROM execution_events WHERE root_job_id = %s AND seq > %s ORDER BY seq LIMIT %s""",
            (root_id, after, limit),
        )
        events = []
        for row in rows:
            trace = row.pop("trace") or {}
            events.append(ExecutionEvent(trace_id=root_id, **row, **trace))
        return events
