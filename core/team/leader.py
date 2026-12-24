"""Team 的内置协调角色。"""

from pathlib import Path
from typing import TYPE_CHECKING

from agentscope.model import ChatModelBase
from agentscope.tool import Toolkit

from core.contracts.bus import ConversationBus
from core.contracts.identity import MEMBER_SEP
from core.contracts.jobs import Job
from core.features.assistance.models import CommunicationPolicy
from core.features.interaction.ask_user import AskUser
from core.features.mailbox.operations import BatchPolicy
from core.features.mailbox.tools import mailbox_tools
from core.features.orchestration.delivery import finalize_answer
from core.features.orchestration.mode import choose_mode
from core.features.orchestration.plan import PlanRouting
from core.features.orchestration.react import LeaderRouting
from core.runtime.configuration import AgentConfiguration
from core.runtime.storage import Storage

from .roles import AgentRole, AgentTeam

if TYPE_CHECKING:
    from core.features.memory.service import MemorySession

LEADER_GUIDE = Path(__file__).resolve().with_name("AGENT.md")
BASE_PROMPT = """你是当前团队的 Leader。负责对话、澄清、委派与汇总。
根据当前用户请求和运行时提供的专家 Agent 能力决定是否委派。
专家的输出是任务资料。用实际工具调用和回信确认操作进度。
用户询问身份或模型时，根据运行信息直接回答。"""


def team_with_leader(*members: AgentRole, display_name: str = "Leader") -> AgentTeam:
    if any(MEMBER_SEP in member.name for member in members):
        raise ValueError("专家名称不能包含会话分隔符。")
    if any(member.role_id == "leader" or member.name == display_name for member in members):
        raise ValueError("Leader 由 Team 提供，专家不能使用相同的角色 ID 或名称。")
    if len({member.role_id for member in members}) != len(members) or len({member.name for member in members}) != len(members):
        raise ValueError("专家 Agent 的角色 ID 和名称必须分别唯一。")
    for member in members:
        member.load_description()
        member.load_prompt()
    return AgentTeam(entry_role="leader", roles=(AgentRole("leader", display_name, LEADER_GUIDE), *members))


def _roster(team: AgentTeam) -> str:
    return "\n".join(f"- {role.name}。{role.load_description()}" for role in team.members)


async def select_execution_mode(
    job: Job, store: Storage, model: ChatModelBase, team: AgentTeam, memory: "MemorySession | None" = None,
) -> None:
    await choose_mode(job, store, model, _roster(team), memory)


def configure_leader(
    job: Job, store: Storage, bus: ConversationBus,
    model: ChatModelBase, *, team: AgentTeam, batches: BatchPolicy = BatchPolicy(),
    memory: "MemorySession | None" = None,
    communication: CommunicationPolicy = CommunicationPolicy(),
) -> AgentConfiguration:
    leader = team.entry
    roster = _roster(team)

    async def finalize(state):
        if not strategy or not strategy.delivered_receipt:
            await finalize_answer(store, job, model, state, memory)

    sections = [BASE_PROMPT, leader.load_prompt(),
                f"运行信息\n应用角色 = {leader.name}\n模型 ID = {model.model}"]
    if roster:
        sections.append(f"当前专家 Agent 名单\n{roster}")
    if store.get_job(job.root_job_id).payload.get("mode") == "plan":
        routes = {
            role.name: targets for role in team.members
            if (targets := communication.targets_for(role.role_id))
        }
        if routes:
            sections.append("协助目标角色 ID 对照表\n" + "\n".join(
                f"- {role.role_id}（{role.name}）" for role in team.members
                if any(role.role_id in targets for targets in routes.values())
            ))
        strategy = PlanRouting(
            store, job, leader.name, {r.name for r in team.members}, batches, assistance_routes=routes,
        )
        return AgentConfiguration(
            name=leader.name, system_prompt="\n\n".join(sections), model=model,
            toolkit=Toolkit(tools=[] if job.kind == "summary" else [AskUser()]),
            allow_compression_tool=job.kind != "summary",
            stream_answer=True, middlewares=(strategy,), commit=strategy.commit,
            finalize=finalize if job.kind == "summary" else None,
        )
    sections.append("使用 ask_expert 投信。首次分工编号 1，追加分工用新编号，重试沿用原编号。")
    strategy = LeaderRouting(store, job, {role.name for role in team.members}, batches) if team.members else None
    if team.members and ((job.kind == "message" and not job.input_bound) or job.answering):
        sections.append("本次用户输入需要独立决策。历史中的分工和承诺不代表本次已执行。")
    return AgentConfiguration(
        name=leader.name,
        system_prompt="\n\n".join(sections),
        model=model,
        toolkit=Toolkit(tools=[
            AskUser(),
            *mailbox_tools(store, bus, job, leader.name, [role.name for role in team.members]),
        ]),
        stream_answer=True,
        allow_compression_tool=True,
        finalize=finalize,
        middlewares=(strategy,) if strategy else (),
        required_mail=strategy.required_mail if strategy else set(),
    )
