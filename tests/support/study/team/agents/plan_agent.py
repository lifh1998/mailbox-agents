"""学习计划管理员拥有本会话的计划读写能力。"""

from collections.abc import Awaitable, Callable
from pathlib import Path

from agentscope.model import ChatModelBase
from agentscope.tool import ToolBase, Toolkit

from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import member_tools
from core.agents.mailbox.tools import report_key
from core.agents.tools.ask_user import AskUser
from core.domain.jobs import Job
from core.runtime import ConversationBus
from core.team.member import member_prompt
from core.team.roles import AgentRole, AgentTeam

from ...tools import SAVE_TOOL, plan_tools
from ...tools.plan_store import StudyStore

ROLE = AgentRole(
    "plan", "计划管理员", Path(__file__).resolve().with_name("prompts") / "plan.md",
)


def configure(
    job: Job, store: StudyStore, bus: ConversationBus, wake: Callable[[], Awaitable[None]],
    model: ChatModelBase, *, team: AgentTeam, shared_tools: list[ToolBase],
) -> AgentConfiguration:
    return AgentConfiguration(
        name=ROLE.name,
        system_prompt=member_prompt(ROLE),
        model=model,
        toolkit=Toolkit(tools=[
            *plan_tools(store, job.conversation_id, job),
            *member_tools(store, bus, wake, job, team.entry.name, ROLE.name),
            *shared_tools,
        ]),
        approval_tools=frozenset({SAVE_TOOL}),
        approval_effect_tools=frozenset({SAVE_TOOL}),
        approval_descriptions={SAVE_TOOL: "把预览中的学习计划保存到当前会话，供后续查询。"},
        required_delivery_key=report_key(job),
    )


def configure_legacy_decision(
    job: Job, store: StudyStore, model: ChatModelBase, original_name: str,
) -> AgentConfiguration:
    """在原会话恢复升级前已持久化的计划审批。"""
    return AgentConfiguration(
        name=original_name,
        system_prompt="本轮只负责继续已经提交的审批，并告知用户实际结果。",
        model=model,
        toolkit=Toolkit(tools=[AskUser(), *plan_tools(store, job.conversation_id, job)]),
        stream_answer=True,
        approval_tools=frozenset({SAVE_TOOL}),
        approval_effect_tools=frozenset({SAVE_TOOL}),
    )
