"""协助只允许申请持久化授权范围内的只读操作。"""

from typing import Protocol

from core.contracts.checkpoints import Checkpoint
from core.contracts.interactions import Pause
from core.contracts.jobs import Job
from core.features.workspace.ports import ArtifactStore

from .models import AssistanceRequest, AssistanceResult, CommunicationPolicy


class AssistanceStore(Protocol):
    @property
    def artifacts(self) -> ArtifactStore: ...

    def assistance_policy(self, job: Job, policy: CommunicationPolicy) -> CommunicationPolicy:
        """根据原分工和持久化计划限定正式专家或临时助手的协助范围。"""
        ...

    def assistance_available(self, job: Job, policy: CommunicationPolicy, *, target: str | None = None) -> bool: ...
    def park_assistance(
        self, job: Job, state: Checkpoint, pause: Pause, request: AssistanceRequest, policy: CommunicationPolicy,
    ) -> bool: ...
    def finish_assistance(self, job: Job, result: AssistanceResult, state: Checkpoint | None = None) -> bool: ...
    def assistance_result(self, job: Job) -> tuple[Pause, AssistanceResult]: ...
