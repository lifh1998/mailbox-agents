"""审批前比较稳定记忆，审批恢复时只做确定性的权限和版本复核。"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace

from core.domain.jobs import JobStopped
from core.domain.memory import MemoryDraft, MemoryEntry, MemoryValidationError, normalize
from core.ports.memory_conflicts import Relation
from core.ports.work import run_storage

from .policy import is_sensitive
from .service import MemoryService

logger = logging.getLogger(__name__)
_UNCERTAIN = "存在无法唯一确定的旧约定。请先查询现有记忆，明确需要修改的原主题。"
_STALE = "记忆已变化，请重新核对后再提交。"
_CANDIDATES = 4


@dataclass(frozen=True)
class MemoryReview:
    """审批只持久化范围摘要、判定和旧记录标识。更新主题始终从主库解析。"""

    scope_stamp: str
    relation: Relation = "independent"
    target_id: str | None = None


@dataclass(frozen=True)
class MemoryConflicts:
    service: MemoryService

    def _stamp(self, user_id: str, draft: MemoryDraft) -> str:
        scope = self.service.resources.scope
        if scope is None:
            raise MemoryValidationError("当前存储未提供记忆范围校验。")
        return scope.scope_stamp(user_id, draft.role_id, draft.category)

    def target(self, user_id: str, draft: MemoryDraft, review: MemoryReview) -> MemoryEntry | None:
        """可在审批写事务中执行，不重新调用模型或向量库。"""
        if review.scope_stamp != self._stamp(user_id, draft):
            raise MemoryValidationError(_STALE)
        if review.relation == "independent" and review.target_id is None:
            return None
        if not review.target_id or review.relation not in ("conflict", "duplicate"):
            raise MemoryValidationError(_UNCERTAIN)
        item = self.service.store.find(user_id, draft.role_id, review.target_id)
        if not item or item.role_id != draft.role_id or item.category != draft.category:
            raise MemoryValidationError(_STALE)
        return item

    async def review(
        self, user_id: str, draft: MemoryDraft, pending: Sequence[MemoryDraft] = (),
    ) -> MemoryReview | None:
        judge = self.service.conflicts
        if judge is None or draft.category not in {"preference", "fact"}:
            return None
        store = self.service.store
        if await run_storage(store, store.current, user_id, draft.role_id, draft.key):
            # 指定原主题时仍按原预览逐条确认。自动写入不能借此更新现有记忆。
            return None
        stamp = await run_storage(store, self._stamp, user_id, draft)
        candidates: list[MemoryDraft] = list(await self._candidates(user_id, draft))
        candidates.extend(p for p in pending if p.role_id == draft.role_id and p.category == draft.category)
        if not candidates:
            return MemoryReview(stamp)
        if await run_storage(store, self._stamp, user_id, draft) != stamp:
            raise MemoryValidationError(_STALE)
        for item in candidates:
            if normalize(item.content) == normalize(draft.content):
                return MemoryReview(stamp, "duplicate", item.memory_id if isinstance(item, MemoryEntry) else None)
        try:
            async with asyncio.timeout(5):
                relations = await judge.judge(draft, candidates)
        except JobStopped:
            raise
        except Exception as exc:
            logger.warning("记忆冲突判别失败 (%s)。", type(exc).__name__)
            raise MemoryValidationError(_UNCERTAIN) from None
        if len(relations) != len(candidates):
            raise MemoryValidationError(_UNCERTAIN)
        matches = [(r, item) for r, item in zip(relations, candidates) if r != "independent"]
        if not matches:
            return MemoryReview(stamp)
        if len(matches) != 1 or matches[0][0] not in ("conflict", "duplicate"):
            raise MemoryValidationError(_UNCERTAIN)
        relation, item = matches[0]
        return MemoryReview(stamp, relation, item.memory_id if isinstance(item, MemoryEntry) else None)

    async def automatic(
        self, user_id: str, draft: MemoryDraft, pending: Sequence[MemoryDraft],
    ) -> MemoryDraft | None:
        """检查本批已选条目和有效旧记录。只允许独立的新内容进入写入队列。"""
        if self.service.conflicts is None:
            return draft
        if any(p.role_id == draft.role_id and p.key == draft.key for p in pending):
            return None
        review = await self.review(user_id, draft, pending)
        if not review or review.relation != "independent":
            return None
        return replace(draft, scope_stamp=review.scope_stamp)

    async def _candidates(self, user_id: str, draft: MemoryDraft) -> list[MemoryEntry]:
        """仅向判别器提供可管理的同类记忆，不登记用户访问次数。"""
        def eligible(item: MemoryEntry) -> bool:
            return (item.user_id == user_id and item.role_id == draft.role_id and item.category == draft.category
                    and not is_sensitive(f"{item.key}\n{item.content}"))

        store = self.service.store
        recent = await run_storage(store, store.candidates, user_id, draft.role_id)
        items = {item.memory_id: item for item in recent if eligible(item)}
        scores = {}
        if self.service.semantic and (items or len(recent) == 500):
            try:
                hits = await self.service.semantic.search(
                    user_id, draft.role_id, draft.content, category=draft.category, limit=_CANDIDATES,
                )
            except JobStopped:
                raise
            except Exception as exc:
                logger.warning("冲突候选使用本地检索 (%s)。", type(exc).__name__)
                hits = []
            for hit in hits:
                item = items.get(hit.memory_id) or await run_storage(
                    store, store.find, user_id, draft.role_id, hit.memory_id,
                )
                if item and item.version == hit.version and eligible(item) and 0 < hit.score <= 1:
                    items[item.memory_id] = item
                    scores[item.memory_id] = hit.score
        if not items:
            return []
        recent = list(items.values())
        ranked = await asyncio.to_thread(
            self.service.retriever.rank, recent, draft.content, _CANDIDATES,
            include_defaults=False, semantic_scores=scores,
        )
        # 向量尚未同步、短句无共同词时，少量最近约定仍可供只读判别。
        return ranked or recent[:_CANDIDATES]
