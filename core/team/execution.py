"""按专家名册选取角色、授权工具、决定重试资格及自动执行模式。"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from agentscope.model import ChatModelBase

from core.agents.configuration import AgentConfiguration
from core.agents.context.compression import ContextCompressor
from core.agents.context.projection import Dialogue
from core.agents.workspace import APPROVAL_ACTIONS, Workspace
from core.domain.jobs import Job
from core.domain.operations import BatchPolicy
from core.ports.bus import ConversationBus
from core.ports.storage import Storage

from .leader import configure_leader, select_execution_mode, team_with_leader
from .member import MemberRegistration


class TeamExecution:
    def __init__(
        self, store: Storage, model: ChatModelBase, members: Sequence[MemberRegistration], leader_name: str,
        workspace: Workspace | None = None,
    ) -> None:
        self._store = store
        self._workspace = workspace
        self._model = model
        self._team = team_with_leader(*(member.role for member in members), display_name=leader_name)
        # 空名册也要检查旧分工，避免在调度启动后才发现专家已移除。
        bind_roles = getattr(store, "bind_roles", None)
        if bind_roles is not None:
            bind_roles(tuple(role.identity() for role in self._team.members))
        elif members:
            raise TypeError("使用专家 Agent 的存储驱动必须支持 bind_roles 及持久邮箱身份。")
        self._members = {member.role.role_id: member for member in members}
        self._batches = BatchPolicy(frozenset(m.role.name for m in members if m.batch_operation))

    def configure(self, job: Job, bus: ConversationBus, wake: Callable[[], Awaitable[None]]) -> AgentConfiguration:
        role = self._team.role_for(job)
        if role == self._team.entry:
            config = configure_leader(
                job, self._store, bus, wake, self._model, team=self._team, batches=self._batches,
            )
        else:
            config = self._members[role.role_id].configure(
                self._store, job, bus, wake, self._team.entry.name, self._model,
            )
        if not self._workspace:
            return config
        # Plan Leader 只做分析，业务写入和文件发布由分工中的专家完成。
        approvals = {} if config.commit else APPROVAL_ACTIONS
        policy = self._workspace.for_role(role.role_id)
        prompt = (
            "\n工作空间按用户、会话、角色和任务隔离。list_files 可查看当前可读文件。"
            "优先使用 read_result 和 query_result。新文件默认角色私有，task 文件随任务结束失效。"
            "跨角色请用 attachments。只有用户明确要求时才申请共享或收藏，不能把共享当作业务成功。"
        )
        if policy.sandbox:
            prompt += (
                "复杂分析可用 execute_python。仅通过 files 映射输入别名和结果 ID，inputs 提供文本，"
                "print 简短结论，emit(value) 一次生成文件。运行间不保留变量。"
            )
        return replace(
            config, workspace=policy, system_prompt=config.system_prompt + prompt,
            approval_tools=config.approval_tools | frozenset(approvals),
            approval_effect_tools=config.approval_effect_tools | frozenset(approvals),
            approval_descriptions={**config.approval_descriptions, **approvals},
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
