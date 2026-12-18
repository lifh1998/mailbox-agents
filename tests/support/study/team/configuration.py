"""学习团队的入口与角色路由。"""

from collections.abc import Awaitable, Callable, Mapping

from agentscope.model import ChatModelBase
from agentscope.tool import ToolBase

from core import AgentScopeSessionManager
from core.agents.configuration import AgentConfiguration
from core.domain.jobs import Job
from core.ports.bus import WakeSignal
from core.runtime import ConversationBus, InMemoryConversationBus
from core.team.leader import configure_leader, team_with_leader

from ..tools.plan_store import StudyStore
from ..tools.plans import plan_approval_preview
from .agents import concept_agent, exercise_agent, plan_agent

_ROLE_BUILDERS = {
    concept_agent.ROLE: concept_agent.configure,
    exercise_agent.ROLE: exercise_agent.configure,
    plan_agent.ROLE: plan_agent.configure,
}
STUDY_TEAM = team_with_leader(*_ROLE_BUILDERS, display_name="教学协调员")


def configure_study_agent(
    job: Job, store: StudyStore, bus: ConversationBus, wake: Callable[[], Awaitable[None]],
    model: ChatModelBase, shared_tools: Mapping[str, ToolBase],
) -> AgentConfiguration:
    role = STUDY_TEAM.role_for(job)
    if role == STUDY_TEAM.entry:
        if job.deciding:
            return plan_agent.configure_legacy_decision(job, store, model, role.name)
        return configure_leader(job, store, bus, wake, model, team=STUDY_TEAM)
    return _ROLE_BUILDERS[role](
        job, store, bus, wake, model, team=STUDY_TEAM,
        shared_tools=[shared_tools[name] for name in role.shared_tool_names],
    )


def create_study_service(
    store: StudyStore,
    shared_tools: Mapping[str, ToolBase],
    model: ChatModelBase,
    *,
    bus_factory: Callable[[str], ConversationBus] = InMemoryConversationBus,
    signal: WakeSignal | None = None,
) -> AgentScopeSessionManager:
    available = dict(shared_tools)
    missing = sorted({
        name for role in STUDY_TEAM.roles for name in role.shared_tool_names if name not in available
    })
    if missing:
        raise ValueError(f"角色所需工具未注册：{'、'.join(missing)}")

    def retryable(job: Job) -> bool:
        try:
            role = STUDY_TEAM.role_for(job)
        except ValueError:
            return False
        # 团队内建的写入工具有去重键，共享工具需要声明只读。
        return all(available[name].is_read_only for name in role.shared_tool_names)

    return AgentScopeSessionManager(
        store,
        lambda job, bus, wake: configure_study_agent(job, store, bus, wake, model, available),
        entry_name=STUDY_TEAM.entry.name,
        retryable=retryable,
        approval_preview=plan_approval_preview,
        bus_factory=bus_factory,
        signal=signal,
        wait_for_members=True,
    )
