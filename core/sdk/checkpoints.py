"""AgentScope 检查点、信件格式及其公开投影。此处不读取存储。"""

from collections.abc import Callable, Iterator
from hashlib import sha256

from agentscope.message import HintBlock
from agentscope.state import AgentState

from core.contracts.checkpoints import MessageDelta, TraceEvent
from core.contracts.sessions import ChatMessage

from .message_projection import pending_state, visible_messages
from .messages import final_answers, letter_text, visible_block
from .state import ROOT_METADATA, has_delivery_draft, interrupt_pending, read_pause, retained_memory
from .state_codec import StateCodec


class AgentScopeCheckpoints:
    """保持已有状态和信件 JSON，恢复时仅允许按当前名册更新回复作者。"""

    encode = staticmethod(StateCodec.encode)
    pending = staticmethod(pending_state)
    retained_memory = staticmethod(retained_memory)
    interrupt_pending = staticmethod(interrupt_pending)
    read_pause = staticmethod(read_pause)
    has_delivery_draft = staticmethod(has_delivery_draft)

    @staticmethod
    def empty(session_id: str) -> AgentState:
        return AgentState(session_id=session_id)

    @staticmethod
    def decode(
        data: str, session_id: str, *, author: Callable[[str], str] | None = None,
    ) -> AgentState:
        state = StateCodec.decode(data, session_id)
        if author is not None and (reply := state.get_reply_message()):
            reply.name = author(reply.name)
        return state

    @staticmethod
    def encode_letter(source: str, hint: str) -> str:
        return HintBlock(source=source, hint=hint).model_dump_json()

    @staticmethod
    def decode_letter(data: str) -> HintBlock:
        return HintBlock.model_validate_json(data)

    def letter_text(self, data: str) -> str:
        return letter_text(self.decode_letter(data))

    @staticmethod
    def events(state: AgentState, root_id: str) -> Iterator[TraceEvent]:
        reply = state.get_reply_message()
        if not reply or reply.metadata.get(ROOT_METADATA) != root_id:
            return
        for block in reply.content:
            if event := visible_block(reply.id, block):
                yield event.kind, event.content, event.options

    @staticmethod
    def answers(state: AgentState, root_id: str | None) -> dict[str, tuple[str, str]]:
        return final_answers(state.context, root_id)

    @staticmethod
    def message_delta(state: AgentState, count: int | None, anchor: str | None) -> MessageDelta:
        # SDK 会向最后一条回复追加工具结果或文本。只复用已验证且已封存的前缀。
        start = 0
        sealed = max(0, len(state.context) - 1)
        digest = sha256()
        for index, msg in enumerate(state.context[:sealed], 1):
            digest.update(msg.model_dump_json().encode())
            if index == count and digest.hexdigest() == anchor:
                start = index
        tail = state.context[start:]
        hints = [block.id for msg in tail for block in msg.content if isinstance(block, HintBlock)]

        def messages(reports: set[str]) -> Iterator[tuple[int, ChatMessage]]:
            for index, msg in enumerate(tail, start):
                for item in visible_messages(msg, reports):
                    yield index, item

        return MessageDelta(start, sealed, digest.hexdigest(), hints, messages)
