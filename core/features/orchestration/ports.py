"""编排策略可原子保存步骤、投递分工、读取回执。"""

from typing import Protocol

from core.contracts.jobs import Job
from core.features.mailbox.ports import MailboxStore

from .models import Plan


class PlanReader(Protocol):
    def get(self, root_id: str) -> Plan | None: ...


class OrchestrationStore(MailboxStore, Protocol):
    @property
    def plans(self) -> PlanReader: ...
    def choose_mode(self, job: Job, mode: str) -> None: ...
    def save_execution_plan(self, job: Job, plan: Plan, leader: str) -> None: ...
