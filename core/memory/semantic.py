"""向量检索与投递共享同一编码空间。后台投递和前台召回互不等待。"""

import asyncio
import math
from dataclasses import dataclass

from core.domain.memory_index import IndexTicket, VectorHit
from core.ports.memory_index import DenseEncoder, MemoryVectorIndex

from .policy import default_key, is_sensitive


@dataclass(frozen=True)
class SemanticMemory:
    """target 标识索引位置和编码规格。变更目标时存储会为新目标回填。"""

    target: str
    encoder: DenseEncoder
    index: MemoryVectorIndex
    min_score: float = 0.55
    timeout: float = 2.0
    rebuild: bool = False

    def __post_init__(self) -> None:
        if not self.target.strip():
            raise ValueError("向量索引目标不能为空。")
        if not 0 <= self.min_score <= 1 or not 0 < self.timeout <= 30:
            raise ValueError("相似度阈值应在 0 到 1 之间，检索超时应大于 0 且不超过 30 秒。")

    async def search(
        self, user_id: str, role_id: str, query: str, *, category: str | None, limit: int,
    ) -> list[VectorHit]:
        if not query.strip() or is_sensitive(query):
            return []
        # 给可能已失效的候选留空间。绝不放宽用户、角色、类别过滤来凑满条数。
        scan = min(80, max(10, limit * 4))
        async with asyncio.timeout(self.timeout):
            await self.index.prepare()
            vector = await self.encoder.encode(query)
            hits = await self.index.search(user_id, role_id, vector, category=category, limit=scan)
        return [hit for hit in hits[:scan] if math.isfinite(hit.score) and hit.score >= self.min_score]

    async def deliver(self, ticket: IndexTicket) -> None:
        item = ticket.entry
        # 自动生成的主题是摘要标识，避免让随机字符影响语义。
        document = ""
        if item is not None:
            document = item.content if item.key == default_key(item.content) else f"{item.key}\n{item.content}"
        if item is None or is_sensitive(document):
            await self.index.delete(ticket.memory_id, ticket.version)
            return
        await self.index.prepare()
        vector = await self.encoder.encode(document)
        await self.index.upsert(item, vector)
