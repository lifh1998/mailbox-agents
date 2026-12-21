"""把一个 AgentScope 状态投影为会话层可读取的消息和交互断点。"""

from collections.abc import Callable
from dataclasses import dataclass

from agentscope.message import HintBlock, TextBlock, ToolCallBlock, ToolResultBlock, ToolResultState
from agentscope.state import AgentState

from core.agents.tools.ask_user import AskUser, pending_question
from core.agents.tools.memory import MEMORY_PREVIEW
from core.domain.memory import MEMORY_WRITE_TOOLS
from core.ports.session import SnapshotReader
from core.ports.storage import StateReader
from core.schemas import ChatMessage, PendingApproval, PendingQuestion

from .approval import CARD_KEY, pending_calls
from .messages import letter_text, public_text
from .state import ROOT_METADATA
from .workspace import APPROVAL_ACTIONS, FILE_PREVIEW

ApprovalPreview = Callable[[list[ToolCallBlock]], list[str]]


@dataclass(frozen=True)
class AgentSnapshot:
    state: AgentState
    preview: ApprovalPreview | None = None

    @classmethod
    def reader(cls, store: StateReader, preview: ApprovalPreview | None = None) -> SnapshotReader:
        """每次查询都从当前读事务加载，避免跨请求复用可变的 AgentState。"""
        return lambda key: cls(store.load(key), preview)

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
        messages = []
        for msg in self.state.context:
            if msg.role not in ("user", "assistant"):
                continue
            root_id = msg.metadata.get(ROOT_METADATA)
            # text 保留既有展示内容。工具、信件之前的准备性文字不进入候选答复。
            parts: list[str] = []
            answer_start = 0
            for block in msg.content:
                if isinstance(block, TextBlock):
                    parts.append(block.text)
                    continue
                if isinstance(block, HintBlock) and block.id in report_ids:
                    if parts:
                        messages.append(ChatMessage(role=msg.role, text="\n".join(parts), root_job_id=root_id))
                        parts.clear()
                    messages.append(ChatMessage(
                        role="member", actor=block.source, letter_id=block.id, text=public_text(letter_text(block)),
                        root_job_id=root_id,
                    ))
                elif (isinstance(block, ToolResultBlock) and block.name == AskUser.name
                      and block.state == ToolResultState.SUCCESS and isinstance(block.output, str)):
                    parts.append(block.metadata["question"])
                    messages.append(ChatMessage(role="assistant", text="\n".join(parts), root_job_id=root_id))
                    messages.append(ChatMessage(role="user", text=block.output, root_job_id=root_id))
                    parts.clear()
                if isinstance(block, (ToolCallBlock, ToolResultBlock, HintBlock)):
                    answer_start = len(parts)
            if parts:
                text = "\n".join(parts)
                answer = "\n".join(parts[answer_start:]) if msg.role == "assistant" else ""
                messages.append(ChatMessage(
                    role=msg.role, text=text, root_job_id=root_id, answer_text=answer if answer.strip() else None,
                ))
        return messages
