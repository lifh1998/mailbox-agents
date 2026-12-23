"""冲突判别器只能比较候选，不能选择用户、修改或删除记忆。"""

from collections.abc import Sequence
from typing import Literal, Protocol, runtime_checkable

from core.domain.memory import MemoryDraft

Relation = Literal["conflict", "duplicate", "independent", "uncertain"]


@runtime_checkable
class ConflictScope(Protocol):
    def scope_stamp(self, user_id: str, role_id: str, category: str) -> str: ...


class ConflictJudge(Protocol):
    async def judge(self, draft: MemoryDraft, candidates: Sequence[MemoryDraft]) -> Sequence[Relation]:
        """依次判断每条候选与新草稿的关系。"""
        ...
