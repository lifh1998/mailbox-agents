"""跨会话历史只能显式读取。引用原始来源，不作为本轮指令、审批或长期记忆。"""

import asyncio
from datetime import datetime, timezone
from time import time
from typing import TYPE_CHECKING

from core.domain.memory import MemoryValidationError
from core.domain.memory_history import HistoryPassage
from core.ports.memory_history import HistoryReader
from core.ports.work import run_storage

from .policy import checked_text

if TYPE_CHECKING:
    from .service import MemorySession


def _citation(item: HistoryPassage) -> dict:
    return {
        "session_id": item.session_id,
        "root_job_id": item.root_id,
        "at": datetime.fromtimestamp(item.created_at, timezone.utc).isoformat(timespec="seconds"),
        "question": item.question,
        "answer_excerpt": item.answer,
        "part": item.part,
    }


class HistorySearch:
    def __init__(self, session: "MemorySession", reader: HistoryReader):
        self._session = session
        self._reader = reader

    async def search(self, query: str, limit: int) -> list[dict]:
        if not self._session.can_search_history:
            raise MemoryValidationError("当前角色不能检索历史问答。")
        query = checked_text(query)
        if type(limit) is not int or not 1 <= limit <= 5:
            raise MemoryValidationError("历史问答每次可查询 1 至 5 条。")
        job = self._session.job
        scope = (job.user_id, job.session_id)
        store = self._session.service.store
        recent = await run_storage(store, self._reader.candidates, *scope)
        pool = {item.memory_id: item for item in recent}
        if not pool:
            return []
        scores: dict[str, float] = {}
        for hit in await self._session.semantic_hits(query, HistoryPassage.category, limit):
            if not 0 < hit.score <= 1:
                continue
            item = pool.get(hit.memory_id) or await run_storage(store, self._reader.find, *scope, hit.memory_id)
            if item is not None and item.version == hit.version:
                pool[item.memory_id] = item
                scores[item.memory_id] = max(scores.get(item.memory_id, 0.0), hit.score)
        ranked = await asyncio.to_thread(
            self._session.service.retriever.rank, list(pool.values()), query, len(pool),
            include_defaults=False, semantic_scores=scores,
        )
        return await run_storage(store, self._confirmed, ranked, scope, limit)

    def _confirmed(self, ranked: list[HistoryPassage], scope: tuple[str, str], limit: int) -> list[dict]:
        job = self._session.job
        # 同一问答只保留最相关的片段，防止长答复占满所有出处。
        results = []
        seen = set()
        for item in ranked:
            if (item.root_id in seen or item.user_id != job.user_id or item.session_id == job.session_id
                    or item.expires_at <= time() or self._reader.find(*scope, item.memory_id) != item):
                continue
            results.append(_citation(item))
            seen.add(item.root_id)
            if len(results) == limit:
                break
        return results
