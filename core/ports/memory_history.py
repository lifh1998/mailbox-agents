"""历史片段的读取范围由当前任务确定。"""

from typing import Protocol

from core.domain.memory_history import HistoryPassage


class HistoryReader(Protocol):
    def candidates(
        self, user_id: str, exclude_session_id: str, limit: int = 500,
    ) -> list[HistoryPassage]: ...

    def find(self, user_id: str, exclude_session_id: str, memory_id: str) -> HistoryPassage | None: ...


class HistoryStore(HistoryReader, Protocol):
    def expire(self) -> None: ...
    def configure(self, *, enabled: bool, days: int, backfill: bool) -> None: ...
