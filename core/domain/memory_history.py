"""成功问答的只读片段，不能作为普通记忆被修改或注入。"""

from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True)
class HistoryPassage:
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
