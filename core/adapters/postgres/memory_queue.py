"""独立于前台工作项的提取队列。事务只覆盖登记、领取和结算。"""

import logging
from collections.abc import Callable
from time import time
from uuid import uuid4

from psycopg import Error

from core.domain.jobs import Job
from core.domain.memory import MEMORY_WRITE_TOOLS, MemoryTicket

from .database import PostgreSQLDatabase

logger = logging.getLogger(__name__)
LEASE_SECONDS = 120
MAX_ATTEMPTS = 3
_DUE = "status IN ('queued','leased') AND available_at <= %s"
_OWNED = "root_id = %s AND token = %s AND attempts = %s AND status = 'leased' AND available_at > %s"
_EXCLUDED_TOOLS = MEMORY_WRITE_TOOLS | {"search_history"}
_SKIP_EXTRACTION = ",".join("%s" for _ in _EXCLUDED_TOOLS)
_FAILURES = frozenset({"timeout", "invalid", "model", "storage", "validation", "extraction_error", "commit_error"})


class MemoryQueue:
    """每根任务最多登记一次。available_at 对等待项表示重试时间，对执行项表示租约截止时间。"""

    def __init__(self, database: PostgreSQLDatabase) -> None:
        self._db = database.connection
        self._transaction = database.transaction
        self.enabled = False
        with self._transaction():
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS memory_extractions (
                    root_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    user_id TEXT NOT NULL,
                    request_seq BIGINT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                    token TEXT,
                    failure TEXT
                )
            """)
            self._db.execute("""
                CREATE INDEX IF NOT EXISTS ix_memory_due ON memory_extractions(available_at, request_seq)
                WHERE status IN ('queued','leased')
            """)

    def enqueue(self, root: Job) -> None:
        """在根任务首次成功的提交点调用。只存来源编号，记忆管理请求不再交给模型提取。"""
        if not self.enabled:
            return
        try:
            # 单独的保存点隔离可选入队失败，主任务仍能正常提交。
            with self._db.transaction():
                self._db.execute(f"""
                    INSERT INTO memory_extractions(root_id, user_id, request_seq)
                    SELECT req.root_job_id, %s, req.seq FROM execution_events req
                    WHERE req.root_job_id = %s AND req.kind = 'request'
                      AND NOT EXISTS (
                          SELECT 1 FROM execution_events e WHERE e.root_job_id = req.root_job_id
                          AND e.kind = 'tool_call' AND e.name IN ({_SKIP_EXTRACTION})
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM jobs j JOIN interactions i ON j.job_id = i.job_id
                          WHERE j.root_job_id = req.root_job_id AND i.kind = 'approval'
                          AND i.request_json::json ->> 'name' IN ({_SKIP_EXTRACTION})
                      )
                    ON CONFLICT(root_id) DO NOTHING
                """, (root.user_id, root.job_id, *_EXCLUDED_TOOLS, *_EXCLUDED_TOOLS))
        except Error as exc:
            # 可选能力的登记失败不能覆盖成功的协作结果，也不在日志中泄露正文。
            logger.warning("记忆提取登记失败 root=%s (%s)", root.job_id, type(exc).__name__)

    def claim(self) -> MemoryTicket | None:
        if not self.enabled or not self._db.execute(
            f"SELECT 1 FROM memory_extractions WHERE {_DUE} LIMIT 1", (time(),),
        ).fetchone():
            return None
        # 可能有多个进程同时发现待办。取得写锁后重新选取，防止重复领取。
        with self._transaction():
            now = time()
            self._db.execute(f"""
                UPDATE memory_extractions SET status='failed', token=NULL, failure='lease_expired'
                WHERE {_DUE} AND attempts >= %s
            """, (now, MAX_ATTEMPTS))
            row = self._db.execute(f"""
                SELECT root_id, attempts FROM memory_extractions WHERE {_DUE}
                ORDER BY available_at, request_seq LIMIT 1
            """, (now,)).fetchone()
            if row is None:
                return None
            ticket = MemoryTicket(row["root_id"], uuid4().hex, row["attempts"] + 1)
            self._db.execute("""
                UPDATE memory_extractions SET status='leased', token=%s, attempts=%s, available_at=%s
                WHERE root_id=%s
            """, (ticket.token, ticket.attempts, now + LEASE_SECONDS, ticket.root_id))
            return ticket

    @staticmethod
    def _claim_key(ticket: MemoryTicket) -> tuple:
        return ticket.root_id, ticket.token, ticket.attempts, time()

    def complete(self, ticket: MemoryTicket, apply: Callable[[str, int], None]) -> bool:
        """只允许有效令牌写入。任一候选写入失败时队列状态与本批变更共同回滚。"""
        with self._transaction():
            if not self.enabled:
                return False
            source = self._db.execute(f"""
                UPDATE memory_extractions SET status='done', token=NULL, failure=NULL
                WHERE {_OWNED} RETURNING user_id, request_seq
            """, self._claim_key(ticket)).fetchone()
            if source is None:
                return False
            apply(source["user_id"], source["request_seq"])
            return True

    def fail(self, ticket: MemoryTicket, reason: str) -> None:
        # 只持久化稳定类别，外部异常消息可能带有密钥或对话。
        category = reason if reason in _FAILURES else "error"
        status = "failed" if ticket.attempts >= MAX_ATTEMPTS else "queued"
        with self._transaction():
            self._db.execute(f"""
                UPDATE memory_extractions SET status=%s, token=NULL, failure=%s, available_at=%s
                WHERE {_OWNED}
            """, (status, category, time() + 2 ** min(ticket.attempts, MAX_ATTEMPTS), *self._claim_key(ticket)))

    def release(self, ticket: MemoryTicket) -> None:
        """主动停机不消耗重试次数。旧持有者不能归还已被接管的工作。"""
        with self._transaction():
            self._db.execute(f"""
                UPDATE memory_extractions SET status='queued', token=NULL, attempts=attempts-1, available_at=0
                WHERE {_OWNED}
            """, self._claim_key(ticket))
