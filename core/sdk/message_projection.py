"""脚本读完整上下文、数据库增量投影共用同一套公开消息规则。"""

from agentscope.message import HintBlock, Msg, TextBlock, ToolResultBlock, ToolResultState
from agentscope.state import AgentState

from core.contracts.redaction import public_text
from core.contracts.sessions import ChatMessage
from core.contracts.tools import ASK_USER_TOOL

from .messages import final_answer_text, letter_text
from .state import ROOT_METADATA


def pending_state(state: AgentState) -> AgentState | None:
    """只保留生成卡片所需的当前回复、待处理调用及其预览。"""
    if not (calls := state.get_awaiting_tool_calls()):
        return None
    reply = state.get_reply_message()
    pending = AgentState(session_id=state.session_id, context=[reply.model_copy(update={"content": calls})])
    pending.reply_id = state.reply_id
    return pending


def visible_messages(msg: Msg, report_ids: set[str]) -> list[ChatMessage]:
    if msg.role not in ("user", "assistant"):
        return []
    messages: list[ChatMessage] = []
    root = msg.metadata.get(ROOT_METADATA)
    parts: list[str] = []
    for block in msg.content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
        elif isinstance(block, HintBlock) and block.id in report_ids:
            if parts:
                messages.append(ChatMessage(role=msg.role, text="\n".join(parts), root_job_id=root))
                parts.clear()
            messages.append(ChatMessage(
                role="member", actor=block.source, letter_id=block.id, text=public_text(letter_text(block)),
                root_job_id=root,
            ))
        elif (isinstance(block, ToolResultBlock) and block.name == ASK_USER_TOOL
              and block.state == ToolResultState.SUCCESS and isinstance(block.output, str)
              and isinstance(block.metadata.get("question"), str)):
            parts.append(block.metadata["question"])
            messages.append(ChatMessage(role="assistant", text="\n".join(parts), root_job_id=root))
            messages.append(ChatMessage(role="user", text=block.output, root_job_id=root))
            parts.clear()
    if parts:
        messages.append(ChatMessage(
            role=msg.role, text="\n".join(parts), root_job_id=root, answer_text=final_answer_text(msg) or None,
        ))
    return messages
