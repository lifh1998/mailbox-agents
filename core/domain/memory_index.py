"""向量只提供候选。只有领取到有效写入任务时才需要记忆正文。"""

from dataclasses import dataclass

from .memory import MemoryEntry
from .memory_history import HistoryPassage


@dataclass(frozen=True)
class VectorHit:
    memory_id: str
    version: int
    score: float


@dataclass(frozen=True)
class IndexTicket:
    """entry 为空表示只清除指定版本，不能删除同主题的新版本。"""

    memory_id: str
    version: int
    token: str
    attempts: int
    entry: MemoryEntry | HistoryPassage | None
