"""AgentState 与领域断点之间的转换，集中定义快照中的持久标识。"""

from typing import Literal

from agentscope.agent import Agent
from agentscope.message import ToolCallState
from agentscope.state import AgentState

from core.contracts.interactions import InteractionKind, Pause
from core.contracts.jobs import Job, JobConflict

ROOT_METADATA = "root_job_id"
JOB_METADATA = "job_id"
DELIVERY_TURN = "member_delivery_turn"
ANSWER_TURN = "leader_answer_turn"
DIALOGUE_THROUGH = "team.dialogue.through"


def read_pause(state: AgentState, kind: InteractionKind | Literal["assistance"]) -> Pause:
    expected = ToolCallState.ASKING if kind == "approval" else ToolCallState.SUBMITTED
    calls = [c for c in state.get_awaiting_tool_calls() if c.state == expected]
    if not state.reply_id or len(calls) != 1:
        raise JobConflict("缺少可恢复的工具断点。")
    call = calls[0]
    return Pause(kind, state.reply_id, call.id, call.name, call.input)


def tag_reply(state: AgentState, job: Job) -> None:
    if (reply := state.get_reply_message()) is not None:
        reply.metadata.update({ROOT_METADATA: job.root_job_id, JOB_METADATA: job.job_id})
        if not job.is_member:
            # 新版快照显式标记尚未交付。旧 SDK 在正常结束时也可能没有 finished_reason。
            reply.metadata[ANSWER_TURN] = None


def has_delivery_draft(state: AgentState, job: Job) -> bool:
    """只认可执行器在 SDK 正常退出、交互回执核对后封存的当前轮次正文。"""
    reply = state.get_reply_message()
    return bool(reply and reply.metadata.get(ROOT_METADATA) == job.root_job_id
                and reply.metadata.get(JOB_METADATA) == job.job_id
                and reply.metadata.get(DELIVERY_TURN) == job.turn_id)


def retained_memory(state: AgentState) -> AgentState | None:
    """专家空闲后只留长期摘要与游标，更近的正式对话由信箱恢复。"""
    if state.summary and DIALOGUE_THROUGH in state.middle_context:
        return AgentState(session_id=state.session_id, summary=state.summary,
                          middle_context={DIALOGUE_THROUGH: state.middle_context[DIALOGUE_THROUGH]})
    return None


def interrupt_pending(state: AgentState, owner: Job | None = None) -> bool:
    """终止未完成的 SDK 调用。清理历史任务时必须核对断点的归属。"""
    reply = state.get_reply_message()
    if reply is None or not state.has_awaiting_tool_calls():
        return False
    if owner and state.reply_id != owner.reply_id and reply.metadata.get(JOB_METADATA) != owner.job_id:
        return False
    list(Agent.interrupt_reply(state, reply.name))
    return True
