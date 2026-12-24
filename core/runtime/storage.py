"""执行引擎的聚合存储接口。各功能仅导入自身使用的子协议。"""

from contextlib import AbstractContextManager
from typing import Protocol, runtime_checkable

from core.contracts.checkpoints import Checkpoint
from core.contracts.identity import MemberIdentity
from core.contracts.interactions import LocalApprovalStore
from core.contracts.jobs import Job, JobReader
from core.contracts.tracing import TraceWriter
from core.contracts.work import Transactional
from core.features.assistance.ports import AssistanceStore
from core.features.memory.ports import MemoryStore
from core.features.orchestration.ports import OrchestrationStore
from core.features.session.ports import ConversationStore


@runtime_checkable
class PagedDispatch(Protocol):
    """可选的有序候选窗口。下个游标为 0 表示本轮已到队尾。"""

    def pending_page(self, after: int, limit: int) -> tuple[list[Job], int]: ...
    def try_conversation(self, conversation: str) -> AbstractContextManager[bool]: ...


class DispatchStore(JobReader, Transactional, TraceWriter, Protocol):
    def pending_jobs(self) -> list[Job]: ...
    def claim_job(self, job_id: str, *, retryable: bool = True) -> Job | None: ...
    def renew_job(self, job: Job) -> bool: ...
    def release_claims(self) -> None: ...
    def recover_jobs(self, *, now: float | None = None) -> list[Job]: ...
    def finish_job(
        self, job: Job, status: str, state: Checkpoint | None = None, detail: str | None = None,
    ) -> bool: ...


class Storage(ConversationStore, DispatchStore, OrchestrationStore, LocalApprovalStore, AssistanceStore, Protocol):
    @property
    def memories(self) -> MemoryStore: ...
    def bind_roles(self, members: tuple[MemberIdentity, ...]) -> None: ...
    def begin_external(self, job: Job) -> bool: ...
    def close(self) -> None: ...
    def save(self, state: Checkpoint) -> None: ...
    def checkpoint_job(self, job: Job, state: Checkpoint) -> None: ...


class StorageFactory(Protocol):
    """每个宿主生命周期返回独立存储，宿主负责调用 close。"""

    def __call__(self) -> Storage: ...
