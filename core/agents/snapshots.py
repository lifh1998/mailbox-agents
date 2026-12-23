"""把一个 AgentScope 状态投影为会话层可读取的消息和交互断点。"""

from collections.abc import Callable
from dataclasses import dataclass

from agentscope.message import ToolCallBlock
from agentscope.state import AgentState

from core.agents.tools.ask_user import pending_question
from core.agents.tools.memory import MEMORY_PREVIEW
from core.domain.memory import MEMORY_WRITE_TOOLS
from core.ports.session import SnapshotReader
from core.ports.storage import StateReader
from core.schemas import ChatMessage, PendingApproval, PendingQuestion

from .approval import CARD_KEY, pending_calls
from .message_projection import visible_messages
from .workspace import APPROVAL_ACTIONS, FILE_PREVIEW

ApprovalPreview = Callable[[list[ToolCallBlock]], list[str]]


@dataclass(frozen=True)
class AgentSnapshot:
    state: AgentState
    preview: ApprovalPreview | None = None

    @classmethod
    def reader(
        cls, store: StateReader, preview: ApprovalPreview | None = None, *, pending_only: bool = False,
    ) -> SnapshotReader:
        """每次查询都从当前读事务加载，避免跨请求复用可变的 AgentState。"""
        load = getattr(store, "load_pending", store.load) if pending_only else store.load
        return lambda key: cls(load(key), preview)

    @property
    def reply_id(self) -> str | None:
        return self.state.reply_id

    @property
    def waiting(self) -> bool:
        return self.state.has_awaiting_tool_calls()

    def question(self, root_id: str) -> PendingQuestion | None:
        return pending_question(self.state, root_id)

    def approval_calls(self) -> dict[str, str]:
        return {call.id: call.name for call in pending_calls(self.state)}

    def approval(self, root_id: str | None = None) -> PendingApproval | None:
        calls = pending_calls(self.state)
        if not calls or not self.reply_id:
            return None
        call = calls[0]
        reply = self.state.get_reply_message()
        if call.name in MEMORY_WRITE_TOOLS:
            preview = reply.metadata.get(MEMORY_PREVIEW, {}) if reply else {}
            if preview.get("call_id") != call.id:
                return None
            return PendingApproval(
                reply_id=self.reply_id, tool_call_id=call.id, root_job_id=root_id, plans=[preview["text"]],
                title="确认遗忘这条记忆？" if call.name == "forget" else "确认保存这条记忆？",
                summary="请核对记忆内容和可见范围。拒绝后将跳过本次变更。",
            )
        file = reply.metadata.get(FILE_PREVIEW, {}) if reply else {}
        if call.name in APPROVAL_ACTIONS and file.get("call_id") == call.id:
            plans = [file["text"]]
        else:
            plans = self.preview([call]) if self.preview else [f"{call.name} {call.input}"]
        copy = reply.metadata.get(CARD_KEY, {}) if reply else {}
        return PendingApproval(reply_id=self.reply_id, tool_call_id=call.id, plans=plans, root_job_id=root_id,
                               **(copy.get("content", {}) if copy.get("call_id") == call.id else {}))

    def messages(self, report_ids: set[str]) -> list[ChatMessage]:
        return [item for msg in self.state.context for item in visible_messages(msg, report_ids)]
