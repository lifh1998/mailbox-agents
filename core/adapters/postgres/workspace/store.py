"""结果元数据、信件授权和读取限额。文件读写期间不持有 PostgreSQL 的写事务。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from math import isfinite
from time import time
from uuid import uuid4

from core.contracts.jobs import Job
from core.features.workspace.models import (
    PROTECTED_KINDS,
    Artifact,
    ArtifactError,
    ArtifactKind,
    ArtifactQuota,
    ArtifactScope,
    ArtifactUsage,
    validate_attachments,
    validate_name,
)
from core.features.workspace.ports import ArtifactBackend

from ..database import PostgreSQLDatabase
from .catalog import UNAVAILABLE, ArtifactCatalog, Audience
from .retention import ArtifactRetention

_ORPHAN_GRACE = 3600


@dataclass(frozen=True)
class SessionArtifacts:
    """用户只能通过 Leader 的会话视图读取。没有伪造的执行租约。"""

    store: "PostgreSQLArtifactStore"
    audience: Audience

    def visible(self, limit: int = 12, offset: int = 0) -> list[Artifact]:
        return self.store.catalog.visible(self.audience, limit, offset, time())

    def get(self, result_id: str) -> Artifact:
        return self.store.catalog.source(self.audience, result_id, time())[0]

    def usage(self) -> ArtifactUsage:
        return self.store.retention.usage(self.audience.user_id)

    async def aread(self, result_id: str) -> str:
        return await self.store.read_as(self.audience, result_id)


class PostgreSQLArtifactStore:
    def __init__(
        self, db: PostgreSQLDatabase, backend: ArtifactBackend, require_running: Callable[[Job], Job],
        *, ttl: float, max_bytes: int, inline_bytes: int, read_limit: int, quota: ArtifactQuota,
    ) -> None:
        limits = (max_bytes, inline_bytes, read_limit)
        if not isfinite(ttl) or ttl <= 0 or any(type(n) is not int or n < 1 for n in limits):
            raise ValueError("结果保留时长、容量和读取配额必须为正数。")
        self._database = db
        self.run_sync = db.run_sync
        self._transaction = partial(db.transaction, resource="artifacts")
        self._db = db.connection
        self._require_running = require_running
        self._backend = backend
        self._ttl = ttl
        self._max_bytes = max_bytes
        self._inline_bytes = min(inline_bytes, max_bytes)
        self._read_limit = read_limit
        self.catalog = ArtifactCatalog(db)
        self.retention = ArtifactRetention(self._db, quota)

    @property
    def inline_bytes(self) -> int:
        return self._inline_bytes

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def read_limit(self) -> int:
        return self._read_limit

    def for_session(self, conversation_id: str) -> SessionArtifacts:
        return SessionArtifacts(self, Audience(conversation_id, conversation_id))

    def usage(self, job: Job) -> ArtifactUsage:
        return self.retention.usage(Audience.of(job).user_id)

    def visible(self, job: Job, limit: int = 12, offset: int = 0) -> list[Artifact]:
        return self.catalog.visible(Audience.of(job), limit, offset, time())

    def get(self, job: Job, result_id: str) -> Artifact:
        return self.catalog.source(Audience.of(job), result_id, time())[0]

    def _access(self, audience: Audience, result_id: str) -> tuple[Artifact, str]:
        # 登记活动任务引用后才让出执行权，沙箱读取期间其他进程不能回收原件。
        with self._transaction(audience.conversation_id):
            now = time()
            source = self.catalog.source(audience, result_id, now)
            self.catalog.touch(audience, result_id, now)
            return source

    def retain_owned(self, job: Job, result_id: str) -> Artifact:
        """申请管理权限前校验原件归属，保护文件直到包含本次人工决定的任务结束。"""
        with self._transaction(job.conversation_id):
            self._require_running(job)
            now = time()
            item = self.catalog.owned(job, result_id, now)
            self.catalog.touch(Audience.of(job), result_id, now)
            return item

    def pin(self, job: Job, result_id: str, pinned: bool = True) -> Artifact:
        if type(pinned) is not bool:
            raise ArtifactError("收藏参数无效。")
        with self._transaction(job.conversation_id):
            self._require_running(job)
            item = self.catalog.owned(job, result_id, time())
            self._db.execute("UPDATE artifacts SET pinned = %s WHERE result_id = %s", (pinned, result_id))
            return replace(item, pinned=pinned)

    def share(
        self, job: Job, result_id: str, scope: ArtifactScope, *, deliverable: bool = False,
    ) -> Artifact:
        with self._transaction(job.conversation_id):
            self._require_running(job)
            item = self.catalog.owned(job, result_id, time())
            scope = ArtifactScope.parse(scope)
            if scope not in (ArtifactScope.USER, ArtifactScope.SESSION) or item.scope.wider_than(scope):
                raise ArtifactError("只能将原件扩大为会话或用户共享。")
            if type(deliverable) is not bool or (
                deliverable and item.kind not in (ArtifactKind.INTERMEDIATE, ArtifactKind.DELIVERABLE)
            ):
                raise ArtifactError("仅中间产物能提升为交付文件。")
            kind = ArtifactKind.DELIVERABLE if deliverable else item.kind
            self._db.execute(
                "UPDATE artifacts SET scope = %s, kind = %s WHERE result_id = %s", (scope.value, kind.value, result_id),
            )
            return replace(item, scope=scope, kind=kind)

    def _read_verified(self, item: Artifact, digest: str) -> str:
        try:
            if item.size_bytes <= self.max_bytes:
                data = self._backend.read(item.result_id, item.size_bytes)
                if len(data) == item.size_bytes and sha256(data).hexdigest() == digest:
                    return data.decode("utf-8")
        except Exception as exc:
            raise ArtifactError(UNAVAILABLE) from exc
        raise ArtifactError(UNAVAILABLE)

    def read(self, job: Job, result_id: str) -> str:
        return self._read_verified(*self._access(Audience.of(job), result_id))

    async def aread(self, job: Job, result_id: str) -> str:
        return await self.read_as(Audience.of(job), result_id)

    async def read_as(self, audience: Audience, result_id: str) -> str:
        source = await self._database.run_sync(self._access, audience, result_id)
        return await asyncio.to_thread(self._read_verified, *source)

    async def evidence(self, job: Job, result_id: str, reply_id: str, call_id: str, tool_name: str) -> str:
        """只允许核验本次工作中完全匹配的原调用。不会把审批原件暴露给目录或模型。"""
        item, digest = await self._database.run_sync(
            self.catalog.source, Audience.of(job), result_id, time(), evidence_job=job.job_id,
        )
        if (item.reply_id, item.call_id, item.tool_name) != (reply_id, call_id, tool_name):
            raise ArtifactError(UNAVAILABLE)
        return await asyncio.to_thread(self._read_verified, item, digest)

    def charge(self, job: Job, limit: int) -> None:
        with self._database.transaction(job.conversation_id):
            self._require_running(job)
            if limit < 1 or not self._db.execute(
                """INSERT INTO artifact_usage(root_job_id, reads) VALUES (%s, 1)
                   ON CONFLICT(root_job_id) DO UPDATE SET reads = artifact_usage.reads + 1
                   WHERE artifact_usage.reads < %s""",
                (job.root_job_id, min(limit, self.read_limit)),
            ).rowcount:
                raise ArtifactError("本次任务读取结果的次数已达上限。")

    def bind_mail(self, seq: int, attachments: list[str]) -> None:
        """与投递共用事务。收件角色确认收信后才有读取权限。"""
        self._db.execute(
            "INSERT INTO artifact_mail(result_id, inbox_seq) SELECT unnest(%s::text[]), %s",
            (attachments, seq),
        )

        self._db.execute(
            """INSERT INTO artifact_refs(result_id, root_job_id)
               SELECT m.result_id, i.root_job_id FROM artifact_mail m JOIN inbox i ON m.inbox_seq=i.seq
               WHERE m.inbox_seq=%s ON CONFLICT DO NOTHING""", (seq,),
        )

    def protect_sources(self, job: Job, ids: tuple[str, ...], scope: ArtifactScope | None = None) -> None:
        self._database.lock_resource("artifacts")
        audience = Audience.of(job)
        now = time()
        for key in ids:
            source, _ = self.catalog.source(audience, key, now)
            if scope is not None and scope.wider_than(source.scope):
                raise ArtifactError("派生文件不能扩大来源文件的访问范围。")
            self.catalog.touch(audience, key, now)

    def _require_standalone(self) -> None:
        if self._database.in_transaction:
            raise ArtifactError("结果写入和回收须在数据库事务外发起。")

    def _publish(self, job: Job, item: Artifact, digest: str) -> tuple[Artifact, list[str]]:
        """写文件期间可能已失去租约或被其他进程抢占额度。核算、回收、登记必须原子提交。"""
        self._require_standalone()
        with self._transaction(job.conversation_id):
            self._require_running(job)
            if existing := self.catalog.existing(item, digest):
                return existing, []
            audience = Audience.of(job)
            victims = self.retention.reclaim_for(audience.user_id, item, time())
            self.catalog.register(audience, item, digest)
            return item, victims

    def _reserve(self, job: Job, item: Artifact, digest: str) -> Artifact | None:
        with self._transaction(job.conversation_id):
            if self._require_running(job).is_assistance:
                raise ArtifactError("协助任务不能写入工作空间。")
            if existing := self.catalog.existing(item, digest):
                return existing
            self.protect_sources(job, item.sources, item.scope)
            self.retention.check_capacity(Audience.of(job).user_id, item)
            return None

    async def save(
        self, job: Job, reply_id: str, call_id: str, tool_name: str, content: str, *,
        scope: ArtifactScope = ArtifactScope.AGENT, kind: ArtifactKind = ArtifactKind.TOOL,
        name: str | None = None, sources: tuple[str, ...] = (),
    ) -> Artifact:
        self._require_standalone()
        scope = ArtifactScope.parse(scope)
        try:
            kind = ArtifactKind(kind)
        except (ValueError, TypeError):
            raise ArtifactError("文件类型无效。") from None
        if (scope == ArtifactScope.TASK and kind in PROTECTED_KINDS
                or kind == ArtifactKind.EVIDENCE and scope != ArtifactScope.AGENT):
            raise ArtifactError("文件类型与访问范围不兼容。")
        if not isinstance(sources, (list, tuple)):
            raise ArtifactError("来源文件列表无效。")
        sources = tuple(validate_attachments(list(sources)))
        data = content.encode("utf-8") if len(content) <= self.max_bytes else None
        if data is None or len(data) > self.max_bytes:
            raise ArtifactError("工具结果超过单份存储上限，请缩小查询范围。")
        now = time()
        item = Artifact(
            "res_" + uuid4().hex, job.job_id, reply_id, call_id, tool_name, len(data), now, now + self._ttl,
            name=validate_name(name if name is not None else "result.txt"), kind=kind, scope=scope, sources=sources,
        )
        digest = sha256(data).hexdigest()
        if existing := await self._database.run_sync(self._reserve, job, item, digest):
            await self.evidence(job, existing.result_id, reply_id, call_id, tool_name)
            await self._database.run_sync(self._require_running, job)
            return existing
        try:
            await asyncio.to_thread(self._backend.write, item.result_id, data)
        except Exception as exc:
            raise ArtifactError("工具结果保存失败。") from exc
        # 发布异常可能发生在数据库已提交、客户端未收到应答时。这时不能删除原件。
        # 未登记的孤儿文件由 cleanup 在宽限期后回查元数据再回收。
        published, victims = await self._database.run_sync(self._publish, job, item, digest)
        if published.result_id != item.result_id:
            victims.append(item.result_id)
        for key in victims:
            try:
                await self._discard(key)
            except (OSError, ArtifactError):
                continue
        return published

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
        retired = await self._database.run_sync(self._retire, cutoff, candidates)
        cleaned = 0
        for key in retired:
            if await self._discard(key):
                cleaned += 1
        return cleaned

    def _retire(self, cutoff: float, candidates: list[str]) -> set[str]:
        # 扫描期间已让出执行权，必须保证元数据的删除不加入其他任务的外层事务。
        self._require_standalone()
        with self._transaction():
            expired = self.retention.sweep(cutoff)
            retained = set()
            if candidates:
                rows = self._db.execute("SELECT result_id FROM artifacts WHERE result_id = ANY(%s)", (candidates,))
                retained = {row["result_id"] for row in rows}
        return set(expired) | (set(candidates) - retained)
