"""记忆检索、向量持久化与可靠投递的独立契约。"""

from typing import Protocol

from core.domain.memory import MemoryEntry
from core.domain.memory_history import HistoryPassage
from core.domain.memory_index import IndexTicket, VectorHit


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
