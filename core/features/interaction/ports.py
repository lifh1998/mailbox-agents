"""本地工具提交与用户交互续接的独立边界。"""

from typing import Protocol

from core.contracts.checkpoints import Checkpoint, StateReader
from core.contracts.interactions import InteractionReader, Pause
from core.contracts.jobs import Job, JobReader
from core.contracts.tracing import TraceWriter
from core.contracts.work import Transactional
from core.features.assistance.models import AssistanceResult


class ApprovalStore(StateReader, Transactional, TraceWriter, Protocol):
    def waiting_job(self, conversation: str, reply_id: str) -> Job | None: ...
    def save(self, state: Checkpoint) -> None: ...


class ResumeStore(JobReader, Protocol):
    @property
    def interactions(self) -> InteractionReader: ...
    def assistance_result(self, job: Job) -> tuple[Pause, AssistanceResult]: ...
    def begin_external(self, job: Job) -> bool: ...
