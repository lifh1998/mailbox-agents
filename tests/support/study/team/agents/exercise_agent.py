"""练习设计员通过 MCP 查找练习并回报结果。"""

from collections.abc import Awaitable, Callable
from pathlib import Path

from agentscope.model import ChatModelBase
from agentscope.tool import ToolBase, Toolkit

from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import member_tools
from core.agents.mailbox.tools import report_key
from core.domain.jobs import Job
from core.runtime import ConversationBus, Storage
from core.team.member import member_prompt
from core.team.roles import AgentRole, AgentTeam

ROLE = AgentRole(
    "exercise", "练习设计员", Path(__file__).resolve().with_name("prompts") / "exercise.md",
    shared_tool_names=("mcp__study__get_venv_exercise",),
)


def configure(
    job: Job, store: Storage, bus: ConversationBus, wake: Callable[[], Awaitable[None]],
    model: ChatModelBase, *, team: AgentTeam, shared_tools: list[ToolBase],
) -> AgentConfiguration:
    return AgentConfiguration(
        name=ROLE.name,
        system_prompt=member_prompt(ROLE),
        model=model,
        toolkit=Toolkit(tools=[*shared_tools, *member_tools(store, bus, wake, job, team.entry.name, ROLE.name)]),
        required_delivery_key=report_key(job),
    )
