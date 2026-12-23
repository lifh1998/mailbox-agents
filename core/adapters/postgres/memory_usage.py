"""使用根任务去重，访问不改变记忆正文、版本、写入时间和过期时间。"""

from collections.abc import Callable, Sequence
from time import time

from core.domain.jobs import Job
from core.domain.memory import MemoryEntry
from core.ports.memory_usage import USAGE_WINDOW, UsageHistory

from .database import TERMINAL_SQL, PostgreSQLDatabase

# 读取和记录都要匹配当前有效版本，不能给并发修订后的新内容计入旧访问。
_VISIBLE_VERSIONS = """
    FROM memories m
    JOIN unnest(%s::text[], %s::integer[]) AS v(memory_id, version) USING (memory_id, version)
    WHERE m.user_id=%s AND m.role_id IN ('', %s) AND (m.expires_at IS NULL OR m.expires_at>%s)
"""


def _keys(entries: Sequence[MemoryEntry]) -> tuple[list[str], list[int]]:
    return [item.memory_id for item in entries], [item.version for item in entries]


class PostgreSQLMemoryUsage:
    def __init__(
        self, database: PostgreSQLDatabase, require_running: Callable[[Job], Job], role_for: Callable[[Job], str],
    ):
        self._db = database.connection
        self._transaction = database.transaction
        self._require_running = require_running
        self._role_for = role_for
        with self._transaction():
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS memory_accesses (
                    memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    root_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                    accessed_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (memory_id, version, root_id)
                );
                CREATE INDEX IF NOT EXISTS ix_memory_access_recent
                    ON memory_accesses(memory_id, version, accessed_at DESC)
            """)

    def recent(self, user_id: str, role_id: str, entries: Sequence[MemoryEntry]) -> UsageHistory:
        if not entries:
            return {}
        rows = self._db.execute(f"""
            SELECT m.memory_id, m.version, ARRAY(
                SELECT a.accessed_at FROM memory_accesses a
                WHERE a.memory_id=m.memory_id AND a.version=m.version
                ORDER BY a.accessed_at DESC LIMIT %s
            ) AS visits
            {_VISIBLE_VERSIONS}
        """, (USAGE_WINDOW, *_keys(entries), user_id, role_id, time()))
        return {(row["memory_id"], row["version"]): row["visits"] for row in rows if row["visits"]}

    def record(self, job: Job, entries: Sequence[MemoryEntry]) -> None:
        if not entries:
            return
        with self._transaction():
            current = self._require_running(job)
            role = self._role_for(current)
            now = time()
            saved = self._db.execute(f"""
                INSERT INTO memory_accesses(memory_id, version, root_id, accessed_at)
                SELECT m.memory_id, m.version, %s, %s {_VISIBLE_VERSIONS}
                ON CONFLICT DO NOTHING RETURNING memory_id
            """, (current.root_job_id, now, *_keys(entries), current.user_id, role, now))
            ids = [row["memory_id"] for row in saved]
            if not ids:
                return
            # 只回收本次触及条目的旧版本和窗口外终态记录，保留未结束根任务的去重凭据。
            self._db.execute(f"""
                DELETE FROM memory_accesses a USING memories m, jobs j
                WHERE a.memory_id=ANY(%s) AND a.memory_id=m.memory_id AND a.root_id=j.job_id
                AND (a.version<>m.version OR (j.status IN {TERMINAL_SQL} AND a.root_id NOT IN (
                    SELECT r.root_id FROM memory_accesses r
                    WHERE r.memory_id=m.memory_id AND r.version=m.version
                    ORDER BY r.accessed_at DESC, r.root_id LIMIT %s
                )))
            """, (ids, USAGE_WINDOW))
