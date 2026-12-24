"""按使用者划分的记忆协议。驱动可独立提供访问统计、历史检索和索引同步。"""

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Literal, Protocol, runtime_checkable

from core.contracts.interactions import InteractionReader
from core.contracts.jobs import Job, JobReader

from .models import HistoryPassage, IndexTicket, MemoryDraft, MemoryEntry, MemoryTicket, VectorHit


class MemoryReader(Protocol):
    def candidates(self, user_id: str, role_id: str, *, offset: int = 0, limit: int = 500) -> list[MemoryEntry]: ...
    def find(self, user_id: str, role_id: str, memory_id: str) -> MemoryEntry | None: ...
    def current(self, user_id: str, role_id: str, key: str) -> MemoryEntry | None: ...


class ExtractionQueue(Protocol):
    def configure_extraction(self, enabled: bool) -> None: ...
    def claim(self) -> MemoryTicket | None: ...
    def complete(self, ticket: MemoryTicket, drafts: Sequence[MemoryDraft]) -> bool: ...
    def fail(self, ticket: MemoryTicket, reason: str) -> None: ...
    def release(self, ticket: MemoryTicket) -> None: ...


class MemoryStore(MemoryReader, ExtractionQueue, Protocol):
    def put(self, job: Job, draft: MemoryDraft) -> MemoryEntry: ...
    def forget(self, job: Job, memory_id: str) -> None: ...


class MemoryEncoder(Protocol):
    """本地向量化端口。稀疏映射的键是特征标识。"""

    def encode(self, text: str) -> Mapping[str, float]: ...


class ExtractionSource(JobReader, Protocol):
    """只允许读取已完成的任务、问答和确认回执。"""

    @property
    def interactions(self) -> InteractionReader: ...
    def children(self, job: Job) -> list[Job]: ...
    def read_snapshot(self) -> AbstractContextManager[None]: ...


class DenseEncoder(Protocol):
    async def encode(self, text: str) -> list[float]: ...


class SemanticSearch(Protocol):
    async def search(
        self, user_id: str, role_id: str, query: str, *, category: str | None, limit: int,
    ) -> list[VectorHit]: ...


class MemoryVectorIndex(Protocol):
    async def prepare(self) -> None:
        """首次连接或断线后恢复索引。失败时避免为无处投递的内容反复付费编码。"""
        ...

    async def search(
        self, user_id: str, role_id: str, vector: list[float], *, category: str | None, limit: int,
    ) -> list[VectorHit]: ...
    async def upsert(self, entry: MemoryEntry | HistoryPassage, vector: list[float]) -> None: ...
    async def delete(self, memory_id: str, version: int) -> None: ...


class MemoryIndexQueue(Protocol):
    def configure(self, target: str, *, rebuild: bool = False) -> None: ...
    def claim(self) -> IndexTicket | None: ...
    def complete(self, ticket: IndexTicket) -> bool: ...
    def fail(self, ticket: IndexTicket) -> None: ...
    def release(self, ticket: IndexTicket) -> None: ...


class HistoryReader(Protocol):
    def candidates(
        self, user_id: str, exclude_session_id: str, limit: int = 500,
    ) -> list[HistoryPassage]: ...

    def find(self, user_id: str, exclude_session_id: str, memory_id: str) -> HistoryPassage | None: ...


class HistoryStore(HistoryReader, Protocol):
    def expire(self) -> None: ...
    def configure(self, *, enabled: bool, days: int, backfill: bool) -> None: ...


USAGE_WINDOW = 8
UsageHistory = Mapping[tuple[str, int], Sequence[float]]


class MemoryUsage(Protocol):
    def recent(self, user_id: str, role_id: str, entries: Sequence[MemoryEntry]) -> UsageHistory: ...
    def record(self, job: Job, entries: Sequence[MemoryEntry]) -> None: ...


Relation = Literal["conflict", "duplicate", "independent", "uncertain"]


@runtime_checkable
class ConflictScope(Protocol):
    def scope_stamp(self, user_id: str, role_id: str, category: str) -> str: ...


class ConflictJudge(Protocol):
    async def judge(self, draft: MemoryDraft, candidates: Sequence[MemoryDraft]) -> Sequence[Relation]:
        """依次判断每条候选与新草稿的关系。"""
        ...
