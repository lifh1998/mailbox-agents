"""专家的交付边界。仅以本次执行项的信箱回执判断是否完成。"""

from agentscope.event import ToolCallStartEvent
from agentscope.message import AssistantMsg, HintBlock, Msg, ToolCallBlock, ToolCallState, ToolResultBlock
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason

from core.agents.state import JOB_METADATA
from core.agents.tools.results import RESULT_TOOLS
from core.agents.workspace import LIST_FILES
from core.domain.jobs import Job
from core.domain.memory import MEMORY_READ_TOOLS
from core.ports.storage import MailboxStore

from .tools import ASK_LEADER_TOOL, REPORT_TOOL

_CORRECTION = "member_delivery_correction"
_DEFERRED_MAIL = "member_deferred_mail"
_MAIL_TOOLS = frozenset({REPORT_TOOL, ASK_LEADER_TOOL})
# 创建文件、计算和共享都可能改变工作空间。纠正漏回信时不能再次执行。
_AUXILIARY = _MAIL_TOOLS | RESULT_TOOLS | MEMORY_READ_TOOLS | {LIST_FILES}


class DeliveryError(RuntimeError):
    """可直接向用户说明的专家回信错误。"""


class MemberTurn:
    """允许一次未交付纠正。检查点记录纠正范围，恢复时不会重新开放业务工具。"""

    def __init__(self, store: MailboxStore, job: Job, key: str, state: AgentState):
        self._store = store
        self._job = job
        self._key = key
        self._scope = next((
            msg.metadata[_CORRECTION]["scope"] for msg in reversed(state.context)
            if msg.metadata.get(_CORRECTION, {}).get("job_id") == job.job_id
        ), None)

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
            conflicts = [call.id for call in pending if call.name in _MAIL_TOOLS]
            if conflicts:
                reply.metadata[_DEFERRED_MAIL] = conflicts

    @staticmethod
    def is_premature(state: AgentState, call: ToolCallBlock) -> bool:
        reply = state.get_reply_message()
        return (reply is not None and call.name in _MAIL_TOOLS
                and call.id in reply.metadata.get(_DEFERRED_MAIL, ()))

    def _has_actions(self, state: AgentState) -> bool:
        return self._job.deciding or any(
            isinstance(block, (ToolCallBlock, ToolResultBlock)) and block.name not in _AUXILIARY
            for msg in state.context
            if msg.id == state.reply_id or msg.metadata.get(JOB_METADATA) == self._job.job_id
            for block in msg.content
        )

    def needs_correction(self, state: AgentState, event: object) -> bool:
        if (self._scope == "mail" and isinstance(event, ToolCallStartEvent)
                and event.tool_call_name not in _MAIL_TOOLS):
            raise DeliveryError("补发回信时已拦截重复的业务调用。请查看原工具的执行结果。")
        if (self._scope or not isinstance(event, Msg) or event.role != "assistant"
                or event.finished_reason != ReplyFinishedReason.COMPLETED
                or self.delivered):
            return False

        reply = state.get_reply_message()
        if not reply or reply.id != event.id:
            return False
        acted = self._has_actions(state)
        self._scope = "mail" if acted else "assignment"
        # 不把未经确认的“已经完成”再次作为模型依据。保留本轮原信及全部工具回执。
        draft = {block.id for block in event.content}
        reply.content[:] = [block for block in reply.content if block.id not in draft]
        reply.metadata[_CORRECTION] = {"job_id": self._job.job_id, "scope": self._scope}
        self._store.record_model_call(
            self._job, "专家交付检查", "未收到回信，仅允许补发回信" if acted else "未开始执行，重新处理本次分工",
        )
        return True

    def prepare(self, model_input: dict, member: str, state: AgentState) -> None:
        if not self._scope or (self._scope == "assignment" and self._has_actions(state)):
            return
        if self._scope == "mail":
            model_input["tools"] = [
                tool for tool in model_input["tools"] if tool["function"]["name"] in _MAIL_TOOLS
            ]
            instruction = "仅根据本次分工的实际工具回执补发回信，禁止再次执行业务操作。"
        else:
            instruction = "本次分工尚无执行回执。先执行本次分工所需的工具，不能将历史结果当成本次执行。"
        reminder = HintBlock(
            source="runtime",
            hint=f"尚未收到本次分工的回信。{instruction}有结论调用 {REPORT_TOOL}，缺少必要信息调用 {ASK_LEADER_TOOL}。",
        )
        model_input["messages"].append(AssistantMsg(member, [reminder]))
