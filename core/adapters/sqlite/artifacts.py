"""结果元数据、信件授权和读取限额。文件读写期间不持有 SQLite 的写事务。"""

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from hashlib import sha256
from math import isfinite
from time import time
from uuid import uuid4

from core.domain.artifacts import Artifact, ArtifactError, is_artifact_id
from core.domain.jobs import TERMINAL, Job
from core.ports.artifacts import ArtifactBackend

from .database import SQLiteDatabase

_UNAVAILABLE = "该结果不可用、无权访问或已过期。"
_ORPHAN_GRACE = 3600
_FIELDS = ", ".join(f"a.{field}" for field in Artifact.__dataclass_fields__)

# 含审批、等待澄清在内的活跃请求，保留发起当时仍然有效的快照。
# 用已持久化的请求时间判断，避免后来发起的新任务让旧结果恢复有效。
_LIVE = f"""
    (a.expires_at > :now OR EXISTS (
        SELECT 1 FROM jobs AS root
        WHERE root.conversation_id = a.conversation_id AND root.kind = 'root'
          AND root.status NOT IN ({','.join(repr(s) for s in sorted(TERMINAL))})
          AND (root.job_id = a.root_job_id OR EXISTS (
              SELECT 1 FROM execution_events AS e WHERE e.root_job_id = root.job_id
                AND e.kind = 'request' AND e.timestamp < a.expires_at
          ))
    ))
"""
_AUTHORIZED = f"""
    a.conversation_id = :session AND (a.actor_session_key = :actor OR EXISTS (
        SELECT 1 FROM artifact_mail AS m JOIN inbox AS i ON i.seq = m.inbox_seq
        WHERE m.result_id = a.result_id AND i.dest = :actor AND i.acked = 1
    )) AND {_LIVE}
"""


class SQLiteArtifactStore:
    def __init__(
        self, db: SQLiteDatabase, backend: ArtifactBackend, require_running: Callable[[Job], None],
        *, ttl: float, max_bytes: int, inline_bytes: int, read_limit: int,
    ) -> None:
        limits = (max_bytes, inline_bytes, read_limit)
        if not isfinite(ttl) or ttl <= 0 or any(type(n) is not int or n < 1 for n in limits):
            raise ValueError("结果保留时长、容量和读取配额必须为正数。")
        self._transaction = db.transaction
        self._db = db.connection
        self._require_running = require_running
        self._backend = backend
        self._ttl = ttl
        self._max_bytes = max_bytes
        self._inline_bytes = min(inline_bytes, max_bytes)
        self._read_limit = read_limit
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS artifacts (
                result_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                actor_session_key TEXT NOT NULL,
                root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                reply_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                digest TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                UNIQUE(job_id, reply_id, call_id)
            );
            CREATE INDEX IF NOT EXISTS ix_artifact_session ON artifacts(conversation_id, created_at);
            CREATE INDEX IF NOT EXISTS ix_artifact_expiry ON artifacts(expires_at);
            CREATE TABLE IF NOT EXISTS artifact_mail (
                result_id TEXT NOT NULL REFERENCES artifacts(result_id),
                inbox_seq INTEGER NOT NULL REFERENCES inbox(seq),
                PRIMARY KEY(result_id, inbox_seq)
            );
            CREATE TABLE IF NOT EXISTS artifact_usage (
                root_job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                reads INTEGER NOT NULL
            );
        """)

    @property
    def inline_bytes(self) -> int:
        return self._inline_bytes

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def read_limit(self) -> int:
        return self._read_limit

    @staticmethod
    def _scope(job: Job) -> dict:
        return {"session": job.conversation_id, "actor": job.actor_session_key, "now": time()}

    def visible(self, job: Job, limit: int = 12) -> list[Artifact]:
        rows = self._db.execute(
            f"""SELECT {_FIELDS} FROM artifacts AS a WHERE {_AUTHORIZED}
                ORDER BY a.created_at DESC, a.rowid DESC LIMIT :limit""",
            {**self._scope(job), "limit": max(0, limit)},
        )
        return [Artifact(**row) for row in rows]

    def _source(self, job: Job, result_id: str) -> tuple[Artifact, str]:
        if not is_artifact_id(result_id):
            raise ArtifactError(_UNAVAILABLE)
        row = self._db.execute(
            f"SELECT {_FIELDS}, a.digest FROM artifacts AS a WHERE a.result_id = :id AND {_AUTHORIZED}",
            {**self._scope(job), "id": result_id},
        ).fetchone()
        if not row:
            raise ArtifactError(_UNAVAILABLE)
        values = dict(row)
        digest = values.pop("digest")
        return Artifact(**values), digest

    def get(self, job: Job, result_id: str) -> Artifact:
        return self._source(job, result_id)[0]

    def _read_verified(self, item: Artifact, digest: str) -> str:
        try:
            if item.size_bytes <= self.max_bytes:
                data = self._backend.read(item.result_id, item.size_bytes)
                if len(data) == item.size_bytes and sha256(data).hexdigest() == digest:
                    return data.decode("utf-8")
        except Exception as exc:
            raise ArtifactError(_UNAVAILABLE) from exc
        raise ArtifactError(_UNAVAILABLE)

    def read(self, job: Job, result_id: str) -> str:
        return self._read_verified(*self._source(job, result_id))

    async def aread(self, job: Job, result_id: str) -> str:
        return await asyncio.to_thread(self._read_verified, *self._source(job, result_id))

    def charge(self, job: Job, limit: int) -> None:
        with self._transaction():
            self._require_running(job)
            if limit < 1 or not self._db.execute(
                """INSERT INTO artifact_usage(root_job_id, reads) VALUES (?, 1)
                   ON CONFLICT(root_job_id) DO UPDATE SET reads = reads + 1 WHERE reads < ?""",
                (job.root_job_id, min(limit, self.read_limit)),
            ).rowcount:
                raise ArtifactError("本次任务读取结果的次数已达上限。")

    def bind_mail(self, seq: int, attachments: list[str]) -> None:
        """与投递共用事务。收件角色确认收信后才有读取权限。"""
        self._db.executemany(
            "INSERT INTO artifact_mail(result_id, inbox_seq) VALUES (?, ?)",
            [(result_id, seq) for result_id in attachments],
        )

    def _existing(self, item: Artifact, digest: str) -> Artifact | None:
        row = self._db.execute(
            f"""SELECT {_FIELDS}, a.digest FROM artifacts AS a
                WHERE job_id = ? AND reply_id = ? AND call_id = ?""",
            (item.job_id, item.reply_id, item.call_id),
        ).fetchone()
        if row is None:
            return None
        values = dict(row)
        if values.pop("digest") != digest or row["tool_name"] != item.tool_name:
            raise ArtifactError("同一工具调用已保存不同结果，不能覆盖原件。")
        return Artifact(**values)

    def _require_standalone(self) -> None:
        if self._db.in_transaction:
            raise ArtifactError("结果写入和回收须在数据库事务外发起。")

    def _publish(self, job: Job, item: Artifact, digest: str) -> Artifact:
        """写文件期间可能失去租约，或已有并发调用完成登记。"""
        self._require_standalone()
        with self._transaction():
            self._require_running(job)
            if existing := self._existing(item, digest):
                return existing
            self._db.execute(
                """INSERT INTO artifacts(result_id, conversation_id, actor_session_key, root_job_id,
                       job_id, reply_id, call_id, tool_name, size_bytes, digest, created_at, expires_at)
                   VALUES (:result_id, :session, :actor, :root, :job_id, :reply_id, :call_id, :tool_name,
                       :size_bytes, :digest, :created_at, :expires_at)""",
                {**asdict(item), **self._scope(job), "root": job.root_job_id, "digest": digest},
            )
            return item

    async def save(self, job: Job, reply_id: str, call_id: str, tool_name: str, content: str) -> Artifact:
        self._require_standalone()
        self._require_running(job)
        data = content.encode("utf-8") if len(content) <= self.max_bytes else None
        if data is None or len(data) > self.max_bytes:
            raise ArtifactError("工具结果超过单份存储上限，请缩小查询范围。")
        now = time()
        item = Artifact("res_" + uuid4().hex, job.job_id, reply_id, call_id, tool_name, len(data), now, now + self._ttl)
        digest = sha256(data).hexdigest()
        if existing := self._existing(item, digest):
            # 元数据命中并不能证明文件仍然完整。
            await self.aread(job, existing.result_id)
            self._require_running(job)
            return existing
        try:
            await asyncio.to_thread(self._backend.write, item.result_id, data)
        except Exception as exc:
            raise ArtifactError("工具结果保存失败。") from exc
        published = None
        try:
            published = self._publish(job, item, digest)
            return published
        finally:
            if published is not item:
                try:
                    await self._discard(item.result_id)
                except OSError:
                    # 不掩盖投递失败或失去执行权的原始异常。清理任务会再次回收孤儿。
                    pass

    async def _discard(self, key: str) -> bool:
        """多个 worker 可能同时回收同一文件。Windows 删除挂起期间可能暂报拒绝访问。"""
        backoff = iter((0.02, 0.1))
        while True:
            try:
                await asyncio.to_thread(self._backend.delete, key)
                return True
            except FileNotFoundError:
                return False
            except PermissionError as exc:
                delay = next(backoff, None)
                if getattr(exc, "winerror", None) not in (5, 32) or delay is None:
                    raise
                await asyncio.sleep(delay)

    async def cleanup(self, *, now: float | None = None) -> int:
        """先撤销过期授权，再删除文件。孤儿扫描跳过新文件，避免与正在发布的结果竞争。"""
        self._require_standalone()
        cutoff = time() if now is None else now
        before = min(cutoff, time()) - _ORPHAN_GRACE
        candidates = await asyncio.to_thread(lambda: list(self._backend.candidates(before)))
        # 扫描期间已让出执行权，必须保证元数据的删除不加入其他任务的外层事务。
        self._require_standalone()
        with self._transaction():
            expired = [row[0] for row in self._db.execute(
                f"SELECT result_id FROM artifacts AS a WHERE NOT {_LIVE}", {"now": cutoff},
            )]
            self._db.executemany("DELETE FROM artifact_mail WHERE result_id = ?", [(key,) for key in expired])
            self._db.executemany("DELETE FROM artifacts WHERE result_id = ?", [(key,) for key in expired])
            retained = {row[0] for row in self._db.execute("SELECT result_id FROM artifacts")} if candidates else set()
        retired = set(expired) | (set(candidates) - retained)
        cleaned = 0
        for key in retired:
            if await self._discard(key):
                cleaned += 1
        return cleaned
