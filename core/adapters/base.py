"""任务存储的公共写入流程。驱动必须提供能够保护读后写的事务。"""

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from time import time
from uuid import uuid4

from core.contracts.checkpoints import Checkpoint
from core.contracts.jobs import Job, JobStopped


class BaseJobStorage(ABC):
    """租约与取消保护适用于任意后端，具体写入由驱动提供。"""

    def __init__(self) -> None:
        self._owner = uuid4().hex

    @abstractmethod
    def transaction(self) -> AbstractContextManager[None]:
        """保护同一事务内的所有读写，允许内部操作加入当前事务。"""

    def conversation_transaction(self, conversation: str) -> AbstractContextManager[None]:
        """旧驱动可继续用原有事务。"""
        return self.transaction()

    @abstractmethod
    def get_job(self, job_id: str) -> Job | None: ...

    @abstractmethod
    def _save_checkpoint(self, job: Job, state: Checkpoint) -> None:
        """在当前事务保存快照和相关执行事件。"""

    @abstractmethod
    def _finish(
        self, job: Job, status: str, state: Checkpoint | None = None, detail: str | None = None,
    ) -> None:
        """在当前事务结算执行项和根任务。"""

    def _owned(self, claim: Job) -> Job | None:
        current = self.get_job(claim.job_id)
        if (current is None or current.status != "running" or current.attempts != claim.attempts
                or current.turn_id != claim.turn_id or current.owner_id != self._owner or claim.owner_id != self._owner
                or (current.lease_until or 0) <= time()):
            return None
        return current

    def _cancelled(self, current: Job) -> bool:
        root = self.get_job(current.root_job_id)
        return current.cancel_requested or root is None or root.cancel_requested

    def _require_running(self, job: Job) -> Job:
        current = self._owned(job)
        if not current or self._cancelled(current):
            raise JobStopped(job.job_id)
        return current

    def checkpoint_job(self, job: Job, state: Checkpoint) -> None:
        with self.conversation_transaction(job.conversation_id):
            self._require_running(job)
            self._save_checkpoint(job, state)

    def finish_job(
        self, job: Job, status: str, state: Checkpoint | None = None, detail: str | None = None,
    ) -> bool:
        with self.conversation_transaction(job.conversation_id):
            current = self._owned(job)
            if current is None:
                return False
            if self._cancelled(current):
                status, state = "cancelled", None
            self._finish(current, status, state, detail)
            return True
