"""正式专家主动追问时的交付与混发保护。"""

from agentscope.message import HintBlock, TextBlock, ToolCallBlock, ToolCallState, ToolResultBlock
from agentscope.state import AgentState

from core.agents.state import DELIVERY_TURN, JOB_METADATA, ROOT_METADATA
from core.domain.assistance import ASK_REQUESTER_TOOL
from core.domain.jobs import Job
from core.ports.storage import MailboxStore

_DEFERRED_MAIL = "member_deferred_mail"


class DeliveryError(RuntimeError):
    """可直接向用户说明的专家回信错误。"""


class MemberAnswer:
    """只交付原分工在最后一次工具调用结束后产生的可见正文。"""

    @staticmethod
    def mark_ready(state: AgentState, job: Job) -> None:
        state.get_reply_message().metadata[DELIVERY_TURN] = job.turn_id

    @staticmethod
    def text(state: AgentState, job: Job) -> str:
        reply = state.get_reply_message()
        if (not reply or state.has_awaiting_tool_calls() or reply.metadata.get(ROOT_METADATA) != job.root_job_id
                or reply.metadata.get(JOB_METADATA) != job.job_id):
            raise DeliveryError("专家的当前分工尚无可交付回复。")
        parts = []
        for block in reversed(reply.content):
            if isinstance(block, (ToolCallBlock, ToolResultBlock, HintBlock)):
                break
            if isinstance(block, TextBlock):
                parts.append(block.text)
        return "\n".join(reversed(parts)).strip()


class MemberTurn:
    """同一分工只有一次正式交接，主动提问后不再继续本轮推理。"""

    def __init__(self, store: MailboxStore, job: Job, key: str):
        self._store = store
        self._job = job
        self._key = key

    @property
    def delivered(self) -> bool:
        return self._store.has_delivery(self._job, self._key)

    @staticmethod
    def inspect_batch(state: AgentState) -> None:
        """SDK 已拼好本次推理的完整调用。记录冲突的信件 ID，跨审批恢复仍然有效。"""
        reply = state.get_reply_message()
        if reply is None:
            return
        pending = [
            block for block in reply.content
            if isinstance(block, ToolCallBlock) and block.state == ToolCallState.PENDING
        ]
        if len(pending) > 1:
            conflicts = [call.id for call in pending if call.name == ASK_REQUESTER_TOOL]
            if conflicts:
                reply.metadata[_DEFERRED_MAIL] = conflicts

    @staticmethod
    def is_premature(state: AgentState, call: ToolCallBlock) -> bool:
        reply = state.get_reply_message()
        return (reply is not None and call.name == ASK_REQUESTER_TOOL
                and call.id in reply.metadata.get(_DEFERRED_MAIL, ()))
