"""按专家名册选取角色、授权工具、决定重试资格及自动执行模式。"""

from collections.abc import Awaitable, Callable, Sequence

from agentscope.model import ChatModelBase

from core.agents.configuration import AgentConfiguration
from core.agents.context.compression import ContextCompressor
from core.agents.context.projection import Dialogue
from core.domain.jobs import Job
from core.domain.operations import BatchPolicy
from core.ports.bus import ConversationBus
from core.ports.storage import Storage

from .leader import configure_leader, select_execution_mode, team_with_leader
from .member import MemberRegistration


class TeamExecution:
    def __init__(
        self, store: Storage, model: ChatModelBase, members: Sequence[MemberRegistration], leader_name: str,
    ) -> None:
        self._store = store
        self._model = model
        self._team = team_with_leader(*(member.role for member in members), display_name=leader_name)
        self._members = {member.role.role_id: member for member in members}
        self._batches = BatchPolicy(frozenset(m.role.name for m in members if m.batch_operation))

    def configure(self, job: Job, bus: ConversationBus, wake: Callable[[], Awaitable[None]]) -> AgentConfiguration:
        role = self._team.role_for(job)
        if role == self._team.entry:
            return configure_leader(
                job, self._store, bus, wake, self._model, team=self._team, batches=self._batches,
            )
        return self._members[role.role_id].configure(
            self._store, job, bus, wake, self._team.entry.name, self._model,
        )

    async def prepare(self, job: Job) -> None:
        if job.kind != "message" and not (job.is_member and job.kind == "inbox"):
            return
        if not job.input_bound:
            state = self._store.load(job.actor_session_key)
            member = self._members[self._team.role_for(job).role_id] if job.is_member else None
            model = (member.model if member else None) or self._model
            dialogue = Dialogue.read(self._store, job, state)
            if await ContextCompressor(self._store, job, model).dialogue(dialogue):
                self._store.checkpoint_job(job, state)
        if job.kind == "message" and self._store.get_job(job.root_job_id).payload.get("mode") == "auto":
            await select_execution_mode(job, self._store, self._model, self._team)

    def retryable(self, job: Job) -> bool:
        try:
            role = self._team.role_for(job)
        except ValueError:
            return False
        if role == self._team.entry:
            return True
        member = self._members[role.role_id]
        # 显式批次仅运行有审批记录保护的独立调用。结果未知的调用由续接器阻止重放。
        return member.retryable or bool(member.batch_operation and job.payload.get("targets"))
