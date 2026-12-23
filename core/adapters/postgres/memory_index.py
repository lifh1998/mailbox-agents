"""版本化索引待办。只持久化来源标识和调度信息，领取时再读取有效正文。"""

from collections.abc import Callable
from time import time
from uuid import uuid4

from psycopg.rows import DictRow

from core.domain.memory import MemoryEntry
from core.domain.memory_history import HistoryPassage
from core.domain.memory_index import IndexTicket

from .database import PostgreSQLDatabase

LEASE_SECONDS = 120
_DUE = "target=%s AND available_at<=%s"
_OWNED = "target=%s AND memory_id=%s AND version=%s AND token=%s AND attempts=%s AND available_at>%s"


class PostgreSQLMemoryIndexQueue:
    """同一目标、记忆和版本只保留一项。租约内的外部调用在事务外进行。

    available_at 兼作重试时间、租约截止时间和成功投递后的到期清理时间。
    永久记忆同步后置空。已删除或修订的版本在下次领取时只返回清理任务。
    """

    def __init__(self, database: PostgreSQLDatabase, entry: Callable[[DictRow], MemoryEntry]) -> None:
        self._db = database.connection
        self._transaction = database.transaction
        self._entry = entry
        self._target: str | None = None
        self.history_lookup: Callable[[str, float], HistoryPassage | None] | None = None
        with self._transaction():
            self._db.execute("""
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
                WHERE available_at IS NOT NULL
            """)

    def configure(self, target: str, *, rebuild: bool = False) -> None:
        """首次登记与回填共用写锁，同目标的其他进程启动时保留进度和租约。"""
        if not isinstance(target, str) or not target.strip():
            raise ValueError("记忆索引目标不能为空。")
        with self._transaction():
            created = self._db.execute("""
                INSERT INTO memory_index_targets(target) VALUES (%s) ON CONFLICT DO NOTHING
            """, (target,)).rowcount
            if created or rebuild:
                self._db.execute("""
                    INSERT INTO memory_index_jobs(target, memory_id, version)
                    SELECT %s, memory_id, version FROM memories
                    WHERE expires_at IS NULL OR expires_at>%s
                    ON CONFLICT (memory_id, version, target)
                    DO UPDATE SET token=NULL, attempts=0, available_at=0
                """, (target, time()))
            if self.history_lookup:
                # 即使普通记忆已建过索引，历史能力也可能是首次开启。
                self._db.execute("""
                    INSERT INTO memory_index_jobs(target, memory_id, version)
                    SELECT %s, memory_id, 1 FROM memory_history WHERE expires_at>%s
                    ON CONFLICT (memory_id, version, target)
                    DO UPDATE SET token=NULL, attempts=0, available_at=0 WHERE %s
                """, (target, time(), rebuild))
        self._target = target

    def enqueue(self, entry: MemoryEntry | HistoryPassage) -> None:
        """由记忆写事务调用。即使当前进程不消费队列，也为已登记的目标投递。"""
        if entry.version > 1:
            self.retire(entry.memory_id, entry.version - 1)
        self._db.execute("""
            INSERT INTO memory_index_jobs(target, memory_id, version)
            SELECT target, %s, %s FROM memory_index_targets ON CONFLICT DO NOTHING
        """, (entry.memory_id, entry.version))

    def retire(self, memory_id: str, version: int) -> None:
        """立即撤销旧投递。若 RPC 尚在途，保留租约截止时间再清理，防止先删后写。"""
        self._db.execute("""
            UPDATE memory_index_jobs SET token=NULL, attempts=0,
                available_at=CASE WHEN token IS NULL THEN 0 ELSE available_at END
            WHERE memory_id=%s AND version=%s
        """, (memory_id, version))

    def _current(self, memory_id: str, version: int, now: float) -> MemoryEntry | HistoryPassage | None:
        if memory_id.startswith("hist_"):
            return self.history_lookup(memory_id, now) if self.history_lookup and version == 1 else None
        row = self._db.execute("""
            SELECT * FROM memories WHERE memory_id=%s AND version=%s
            AND (expires_at IS NULL OR expires_at>%s)
        """, (memory_id, version, now)).fetchone()
        return self._entry(row) if row else None

    def claim(self) -> IndexTicket | None:
        # 空闲轮询不占用团队写锁。进入短事务后重新选择，避免多进程重复领取。
        due = _DUE
        if self.history_lookup is None:
            # 停用后保留已有进度。仅允许清理已被撤销的历史向量，不能上传待办正文。
            due += """ AND (NOT starts_with(memory_id, 'hist_') OR NOT EXISTS (
                SELECT 1 FROM memory_history h WHERE h.memory_id=memory_index_jobs.memory_id
            ))"""
        if self._target is None or not self._db.execute(
            f"SELECT 1 FROM memory_index_jobs WHERE {due} LIMIT 1", (self._target, time()),
        ).fetchone():
            return None
        with self._transaction():
            now = time()
            row = self._db.execute(f"""
                UPDATE memory_index_jobs SET token=%s, attempts=attempts+1, available_at=%s
                WHERE (memory_id, version, target) IN (
                    SELECT memory_id, version, target FROM memory_index_jobs
                    WHERE {due} ORDER BY available_at, memory_id, version LIMIT 1
                )
                RETURNING memory_id, version, token, attempts
            """, (uuid4().hex, now + LEASE_SECONDS, self._target, now)).fetchone()
            if not row:
                return None
            return IndexTicket(**row, entry=self._current(row["memory_id"], row["version"], now))

    def _lease(self, ticket: IndexTicket, now: float) -> tuple:
        return self._target, ticket.memory_id, ticket.version, ticket.token, ticket.attempts, now

    def complete(self, ticket: IndexTicket) -> bool:
        with self._transaction():
            now = time()
            if ticket.entry is None:
                return bool(self._db.execute(
                    f"DELETE FROM memory_index_jobs WHERE {_OWNED}", self._lease(ticket, now),
                ).rowcount)
            current = self._current(ticket.memory_id, ticket.version, now)
            if current is None:
                # 迟到的上传可能晚于清理，必须再删。有效版本租约过期则不能删新持有者的成果。
                self._db.execute("""
                    INSERT INTO memory_index_jobs(target, memory_id, version) VALUES (%s,%s,%s)
                    ON CONFLICT (memory_id, version, target)
                    DO UPDATE SET token=NULL, attempts=0, available_at=0
                """, (self._target, ticket.memory_id, ticket.version))
                return False
            return bool(self._db.execute(f"""
                UPDATE memory_index_jobs SET token=NULL, attempts=0, available_at=%s WHERE {_OWNED}
            """, (current.expires_at, *self._lease(ticket, now))).rowcount)

    def fail(self, ticket: IndexTicket) -> None:
        """外部服务恢复后仍可追平，失败重试最多间隔五分钟。"""
        delay = min(300, 2 ** min(ticket.attempts, 9))
        with self._transaction():
            now = time()
            self._db.execute(f"""
                UPDATE memory_index_jobs SET token=NULL, available_at=%s WHERE {_OWNED}
            """, (now + delay, *self._lease(ticket, now)))

    def release(self, ticket: IndexTicket) -> None:
        with self._transaction():
            self._db.execute(f"""
                UPDATE memory_index_jobs SET token=NULL, attempts=attempts-1, available_at=0 WHERE {_OWNED}
            """, self._lease(ticket, time()))
