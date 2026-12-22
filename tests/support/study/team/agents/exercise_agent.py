"""练习设计员通过 MCP 查找练习并回报结果。"""

from pathlib import Path

from agentscope.model import ChatModelBase
from agentscope.tool import ToolBase, Toolkit

from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import MemberMailbox
from core.domain.jobs import Job
from core.runtime import ConversationBus, Storage
from core.team.member import member_prompt
from core.team.roles import AgentRole, AgentTeam

ROLE = AgentRole(
    "exercise", "练习设计员", Path(__file__).resolve().with_name("prompts") / "exercise.md",
    shared_tool_names=("mcp__study__get_venv_exercise",),
)


def configure(
    job: Job, store: Storage, bus: ConversationBus,
    model: ChatModelBase, *, team: AgentTeam, shared_tools: list[ToolBase],
) -> AgentConfiguration:
    mailbox = MemberMailbox(store, bus, job, team.entry.name, ROLE.name)
    return AgentConfiguration(
        name=ROLE.name,
        system_prompt=member_prompt(ROLE),
        model=model,
        toolkit=Toolkit(tools=[*shared_tools, *mailbox.tools()]),
        mailbox=mailbox,
    )
