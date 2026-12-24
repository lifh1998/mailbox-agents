"""跨会话记忆的策略参数、候选与持久化身份。"""

import math
import unicodedata
from dataclasses import dataclass, field
from typing import ClassVar


def normalize(text: str) -> str:
    """检索、主题定位与存储摘要共享同一文本规范。"""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


class MemoryValidationError(ValueError):
    """可向当前用户展示的记忆操作错误，不包含存储细节。"""


MEMORY_CATEGORIES = frozenset({"preference", "fact", "episode", "temporary"})
MAX_CONTENT = 500
MAX_KEY = 80
MAX_CANDIDATES = 8


@dataclass(frozen=True)
class Memory:
    """显式传给 TeamApp 才启用。事件与临时资料按写入时的策略设置有效期。"""

    auto_extract: bool = True
    auto_recall: bool = True
    enable_tools: bool = True
    top_k: int = 5
    token_budget: int = 1500
    episode_days: int = 90
    temporary_days: int = 14
    detect_conflicts: bool = True
    history: bool = False
    history_days: int = 90
    history_backfill: bool = False

    def __post_init__(self) -> None:
        for flag in (
            self.auto_extract, self.auto_recall, self.enable_tools, self.detect_conflicts,
            self.history, self.history_backfill,
        ):
            if type(flag) is not bool:
                raise ValueError("记忆能力开关必须是布尔值。")
        if self.history_backfill and not self.history:
            raise ValueError("回填历史前需要启用历史检索。")
        limits = {
            "top_k": 20, "token_budget": 32768, "episode_days": 3650,
            "temporary_days": 3650, "history_days": 3650,
        }
        for name, maximum in limits.items():
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name} 必须是 1 到 {maximum} 之间的整数。")

    def retention_days(self, category: str) -> int | None:
        if category == "episode":
            return self.episode_days
        if category == "temporary":
            return self.temporary_days
        return None


@dataclass(frozen=True)
class MemoryDraft:
    """空 role_id 表示当前用户共享。用户身份始终由任务确定。"""

    role_id: str
    key: str
    content: str
    category: str
    importance: float
    expires_at: float | None
    # 异步判别期间的归属范围快照，只随草稿传递，不写入正式记忆。
    scope_stamp: str | None = field(default=None, kw_only=True, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.role_id, str) or self.role_id != self.role_id.strip():
            raise MemoryValidationError("记忆归属无效。")
        if not isinstance(self.key, str) or not self.key.strip() or len(self.key) > MAX_KEY:
            raise MemoryValidationError("主题长度需在 1 到 80 个字符之间。")
        if not isinstance(self.content, str) or not self.content.strip() or len(self.content) > MAX_CONTENT:
            raise MemoryValidationError("记忆正文需在 1 到 500 个字符之间。")
        if not isinstance(self.category, str) or self.category not in MEMORY_CATEGORIES:
            raise MemoryValidationError("未知的记忆类别。")
        if type(self.importance) not in (int, float) or not 0 <= self.importance <= 1:
            raise MemoryValidationError("重要性必须在 0 和 1 之间。")
        if self.expires_at is not None and (
            type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at)
        ):
            raise MemoryValidationError("有效期无效。")


@dataclass(frozen=True)
class MemoryEntry(MemoryDraft):
    memory_id: str
    user_id: str
    created_at: float
    updated_at: float
    source_root_id: str
    version: int
    explicit: bool


@dataclass(frozen=True)
class MemoryTicket:
    root_id: str
    token: str
    attempts: int


@dataclass(frozen=True)
class HistoryPassage:
    """只读的成功问答片段，与普通记忆共用排序和索引。"""

    memory_id: str
    user_id: str
    session_id: str
    root_id: str
    question: str
    answer: str
    created_at: float
    expires_at: float
    part: int

    version: ClassVar[int] = 1
    role_id: ClassVar[str] = "leader"
    category: ClassVar[str] = "history"
    importance: ClassVar[float] = 0.5

    @property
    def key(self) -> str:
        return self.question

    @property
    def content(self) -> str:
        return self.answer

    @property
    def updated_at(self) -> float:
        return self.created_at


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
