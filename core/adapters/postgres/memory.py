"""跨会话记忆。共享与角色私有记录按用户分区，用户身份来自持久执行项。"""

from collections.abc import Callable, Sequence
from dataclasses import replace
from hashlib import sha256
from time import time
from uuid import uuid4

from psycopg.rows import DictRow

from core.domain.identity import MEMBER_SEP
from core.domain.jobs import Job
from core.domain.memory import MAX_CANDIDATES, MemoryDraft, MemoryEntry, MemoryTicket, MemoryValidationError, normalize

from .database import PostgreSQLDatabase
from .memory_history import PostgreSQLMemoryHistory
from .memory_index import PostgreSQLMemoryIndexQueue
from .memory_queue import MemoryQueue
from .memory_usage import PostgreSQLMemoryUsage

_VISIBLE = "user_id = %s AND role_id IN ('', %s) AND (expires_at IS NULL OR expires_at > %s)"
_UNAVAILABLE = "该记忆不可用或无权修改。"


def _digest(value: str) -> str:
    return sha256(normalize(value).encode("utf-8")).hexdigest()


def _entry(row: DictRow) -> MemoryEntry:
    values = {field: row[field] for field in MemoryEntry.__dataclass_fields__ if field in row}
    values["explicit"] = bool(values["explicit"])
    return MemoryEntry(**values)


class PostgreSQLMemoryStore:
    def __init__(self, database: PostgreSQLDatabase, require_running: Callable[[Job], Job]) -> None:
        self._db = database.connection
        self._transaction = database.transaction
        self._require_running = require_running
        self.queue = MemoryQueue(database)
        self.index_queue = PostgreSQLMemoryIndexQueue(database, _entry)
        with self._transaction():
            self._db.execute("""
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
                )
            """)
            self._db.execute("""
                CREATE INDEX IF NOT EXISTS ix_memories_owner
                ON memories(user_id, role_id, updated_at DESC, memory_id)
            """)
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS memory_forgetting (
                    user_id TEXT NOT NULL,
                    role_id TEXT NOT NULL,
                    topic_hash TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    through_seq BIGINT NOT NULL,
                    PRIMARY KEY(user_id, role_id, topic_hash, content_hash)
                )
            """)

        self.usage = PostgreSQLMemoryUsage(database, self._require_running, self._writer)
        self.history = PostgreSQLMemoryHistory(database, self.index_queue)

    def scope_stamp(self, user_id: str, role_id: str, category: str) -> str:
        """仅绑定本次可管理的有效版本。访问统计变化不使审批失效。"""
        rows = self._db.execute("""
            SELECT memory_id, version FROM memories
            WHERE user_id=%s AND role_id=%s AND category=%s AND (expires_at IS NULL OR expires_at>%s)
            ORDER BY memory_id
        """, (user_id, role_id, category, time()))
        stamp = sha256()
        for row in rows:
            stamp.update(f"{row['memory_id']}:{row['version']}\n".encode())
        return stamp.hexdigest()

    def candidates(self, user_id: str, role_id: str, *, offset: int = 0, limit: int = 500) -> list[MemoryEntry]:
        if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= 500:
            raise MemoryValidationError("记忆分页范围无效。")
        rows = self._db.execute(f"""
            SELECT * FROM memories WHERE {_VISIBLE}
            ORDER BY updated_at DESC, memory_id LIMIT %s OFFSET %s
        """, (user_id, role_id, time(), limit, offset))
        return [_entry(row) for row in rows]

    def find(self, user_id: str, role_id: str, memory_id: str) -> MemoryEntry | None:
        row = self._db.execute(
            f"SELECT * FROM memories WHERE {_VISIBLE} AND memory_id = %s", (user_id, role_id, time(), memory_id),
        ).fetchone()
        return _entry(row) if row else None

    def current(self, user_id: str, role_id: str, key: str) -> MemoryEntry | None:
        row = self._db.execute("""
            SELECT * FROM memories WHERE user_id=%s AND role_id=%s AND key=%s
            AND (expires_at IS NULL OR expires_at > %s)
        """, (user_id, role_id, normalize(key), time())).fetchone()
        return _entry(row) if row else None

    @staticmethod
    def _writer(job: Job) -> str:
        if job.is_assistance:
            raise MemoryValidationError(_UNAVAILABLE)
        if not job.is_member and job.actor_session_key == job.conversation_id:
            return "leader"
        if job.is_member and job.identity:
            return job.identity.role_id
        raise MemoryValidationError(_UNAVAILABLE)

    def put(self, job: Job, draft: MemoryDraft) -> MemoryEntry:
        with self._transaction():
            current = self._require_running(job)
            role = self._writer(current)
            if not isinstance(draft, MemoryDraft):
                raise MemoryValidationError("无效记忆。")
            if draft.role_id != role and (role != "leader" or draft.role_id != ""):
                raise MemoryValidationError(_UNAVAILABLE)
            request = self._db.execute("""
                SELECT seq FROM execution_events WHERE root_job_id=%s AND kind='request'
            """, (current.root_job_id,)).fetchone()
            if not request:
                raise MemoryValidationError("缺少记忆来源。")
            if draft.scope_stamp is not None and draft.scope_stamp != self.scope_stamp(
                current.user_id, draft.role_id, draft.category,
            ):
                raise MemoryValidationError("记忆范围已变化，请重新核对后再提交。")
            item = self._save(current.user_id, current.root_job_id, request["seq"], draft, explicit=True)
            if item is None:
                raise MemoryValidationError("记忆已失效或与现有记录冲突。")
            return item

    def forget(self, job: Job, memory_id: str) -> None:
        with self._transaction():
            current = self._require_running(job)
            role = self._writer(current)
            item = self.find(current.user_id, role, memory_id)
            if item is None or (role != "leader" and item.role_id != role):
                raise MemoryValidationError(_UNAVAILABLE)
            # 序号在整库单调递增。删除时已受理的任何同用户请求均不得通过改写正文重新生成记忆。
            self._db.execute("""
                INSERT INTO memory_forgetting(user_id, role_id, topic_hash, content_hash, through_seq)
                VALUES (%s,%s,%s,%s,(SELECT COALESCE(MAX(seq), 0) FROM execution_events))
                ON CONFLICT(user_id, role_id, topic_hash, content_hash)
                DO UPDATE SET through_seq=excluded.through_seq
            """, (current.user_id, item.role_id, _digest(item.key), _digest(item.content)))
            self._delete(item)

    def _delete(self, item: MemoryEntry) -> None:
        self.history.forget(item)
        self._db.execute("DELETE FROM memories WHERE memory_id=%s AND version=%s", (item.memory_id, item.version))
        self.index_queue.retire(item.memory_id, item.version)

    def _forgotten(self, user_id: str, draft: MemoryDraft, fingerprint: str) -> bool:
        return self._db.execute("""
            SELECT 1 FROM memory_forgetting WHERE user_id=%s AND role_id=%s
            AND (topic_hash=%s OR content_hash=%s) LIMIT 1
        """, (user_id, draft.role_id, _digest(draft.key), fingerprint)).fetchone() is not None

    def _save(
        self, user_id: str, root_id: str, request_seq: int, draft: MemoryDraft, *, explicit: bool,
    ) -> MemoryEntry | None:
        now = time()
        if draft.expires_at is not None and draft.expires_at <= now:
            return None
        draft = replace(draft, key=normalize(draft.key), content=draft.content.strip())
        fingerprint = _digest(draft.content)
        if not explicit and self._forgotten(user_id, draft, fingerprint):
            return None
        owner = (user_id, draft.role_id)
        rows = self._db.execute("""
            SELECT * FROM memories WHERE user_id=%s AND role_id=%s AND (key=%s OR fingerprint=%s)
        """, (*owner, draft.key, fingerprint)).fetchall()
        existing = None
        for row in rows:
            if not explicit and row["request_seq"] > request_seq:
                return None
            if row["expires_at"] is not None and row["expires_at"] <= now:
                self._delete(_entry(row))
                continue
            if existing:
                # 一条更新同时撞上两个既有主题。不可静默删除另一份已确认的约定。
                return None
            existing = _entry(row)
        if existing:
            if existing.key != draft.key and explicit and not existing.explicit:
                raise MemoryValidationError("相同内容已有自动记忆。请按原主题重新申请保存。")
            if existing.key != draft.key or (existing.explicit and not explicit):
                return existing
            if (existing.explicit == explicit and _digest(existing.content) == fingerprint
                    and existing.category == draft.category and existing.importance == draft.importance):
                # 更近的相同自动结果同样阻止较旧的不同内容在稍后覆盖它。
                if not explicit:
                    self._db.execute("UPDATE memories SET request_seq=%s WHERE memory_id=%s",
                                     (request_seq, existing.memory_id))
                return existing
            # 同一主题的自动推断不能推翻既有事实。改写需要手动确认。
            if not explicit:
                return None
            if _digest(existing.content) != fingerprint:
                self.history.forget(existing)
        record = self._db.execute("""
            INSERT INTO memories(memory_id, user_id, role_id, key, content, fingerprint, category, importance,
                                 created_at, updated_at, expires_at, source_root_id, request_seq, version, explicit)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)
            ON CONFLICT(user_id, role_id, key) DO UPDATE SET
                content=excluded.content, fingerprint=excluded.fingerprint, category=excluded.category,
                importance=excluded.importance, updated_at=excluded.updated_at, expires_at=excluded.expires_at,
                source_root_id=excluded.source_root_id, request_seq=excluded.request_seq,
                version=memories.version+1, explicit=excluded.explicit
            RETURNING *
        """, ("mem_" + uuid4().hex, *owner, draft.key, draft.content, fingerprint, draft.category,
              draft.importance, now, now, draft.expires_at, root_id, request_seq, explicit)).fetchone()
        item = _entry(record)
        self.index_queue.enqueue(item)
        return item

    def configure_extraction(self, enabled: bool) -> None:
        self.queue.enabled = enabled

    def claim(self) -> MemoryTicket | None:
        return self.queue.claim()

    def complete(self, ticket: MemoryTicket, drafts: Sequence[MemoryDraft]) -> bool:
        def apply(user_id: str, seq: int) -> None:
            if len(drafts) > MAX_CANDIDATES or any(not isinstance(item, MemoryDraft) for item in drafts):
                raise MemoryValidationError("记忆候选数量或格式无效。")
            if self._db.execute(
                "SELECT 1 FROM memory_forgetting WHERE user_id=%s AND through_seq>=%s LIMIT 1", (user_id, seq),
            ).fetchone():
                return
            roles = self._reporters(ticket.root_id)
            # 同批候选相对于同一写入前快照判断，避免条目间互相使快照失效。
            scopes = {(d.role_id, d.category) for d in drafts if d.scope_stamp is not None}
            stamps = {scope: self.scope_stamp(user_id, *scope) for scope in scopes}
            for draft in drafts:
                if draft.scope_stamp is not None and stamps[draft.role_id, draft.category] != draft.scope_stamp:
                    continue
                if draft.role_id and draft.role_id != "leader" and draft.role_id not in roles:
                    raise MemoryValidationError("候选来源角色无效。")
                self._save(user_id, ticket.root_id, seq, draft, explicit=False)

        return self.queue.complete(ticket, apply)

    def _reporters(self, root_id: str) -> set[str]:
        rows = self._db.execute("""
            SELECT DISTINCT r.role_id FROM jobs j JOIN inbox i ON i.source_job_id = j.job_id
            JOIN team_roles r ON j.actor_session_key = j.conversation_id || %s || r.address
            WHERE j.root_job_id=%s AND j.status='succeeded' AND i.root_job_id=j.root_job_id
            AND i.dest=j.conversation_id AND i.acked = TRUE AND i.operation_key LIKE 'report:%%'
        """, (MEMBER_SEP, root_id))
        return {row["role_id"] for row in rows}

    def fail(self, ticket: MemoryTicket, reason: str) -> None:
        self.queue.fail(ticket, reason)

    def release(self, ticket: MemoryTicket) -> None:
        self.queue.release(ticket)
