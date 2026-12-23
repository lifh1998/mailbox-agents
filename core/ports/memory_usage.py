"""记忆驱动的可选访问统计能力。只保留已交付版本的访问时间。"""

from collections.abc import Mapping, Sequence
from typing import Protocol

from core.domain.jobs import Job
from core.domain.memory import MemoryEntry

USAGE_WINDOW = 8
UsageHistory = Mapping[tuple[str, int], Sequence[float]]


class MemoryUsage(Protocol):
    def recent(self, user_id: str, role_id: str, entries: Sequence[MemoryEntry]) -> UsageHistory: ...
    def record(self, job: Job, entries: Sequence[MemoryEntry]) -> None: ...
