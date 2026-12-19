"""外部存储仅处理不透明对象，任务层按会话、执行角色和授权访问。"""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Protocol

from core.domain.artifacts import Artifact
from core.domain.jobs import Job


class ArtifactBackend(ABC):
    """文件或对象存储驱动。阻塞操作由调用方交给工作线程。"""

    @abstractmethod
    def write(self, result_id: str, data: bytes) -> None: ...

    @abstractmethod
    def read(self, result_id: str, size: int) -> bytes: ...

    @abstractmethod
    def delete(self, result_id: str) -> None: ...

    def candidates(self, before: float) -> Iterable[str]:
        """列举可能遗留的旧对象。托管后端可自行清理。"""
        return ()


class ArtifactStore(Protocol):
    """同会话可见目录。模型读取前调用 charge，程序内部核验不扣模型额度。"""

    @property
    def inline_bytes(self) -> int: ...

    @property
    def read_limit(self) -> int: ...

    @property
    def max_bytes(self) -> int: ...

    async def save(self, job: Job, reply_id: str, call_id: str, tool_name: str, content: str) -> Artifact: ...
    def get(self, job: Job, result_id: str) -> Artifact: ...
    def visible(self, job: Job, limit: int = 12) -> list[Artifact]: ...
    def read(self, job: Job, result_id: str) -> str: ...
    async def aread(self, job: Job, result_id: str) -> str: ...
    def charge(self, job: Job, limit: int) -> None: ...
    async def cleanup(self, *, now: float | None = None) -> int: ...
