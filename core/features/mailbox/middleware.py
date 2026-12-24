"""推理前绑定来信，只将当前分工的消息与工具结果交给模型。"""

import json
from typing import TYPE_CHECKING, AsyncGenerator, Callable

from agentscope.event import HintBlockEvent
from agentscope.message import (
    AssistantMsg,
    HintBlock,
    Msg,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
    UserMsg,
)
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason

from core.contracts.bus import EventPublisher
from core.contracts.jobs import Job
from core.contracts.work import conversation_transaction, run_storage
from core.sdk.messages import digest, letter_text
from core.sdk.state import JOB_METADATA, ROOT_METADATA, tag_reply

from .ports import MailboxStore
from .tools import ASK_TOOL
from .turn import MemberTurn

if TYPE_CHECKING:
    from agentscope.agent import Agent


def _interrupted_assignments(state: AgentState, job: Job) -> list[ToolCallBlock]:
    if (job.attempts < 2 or not job.input_bound or job.actor_session_key != job.conversation_id
            or job.deciding):
        return []
    replies = [
        msg for msg in state.context if msg.role == "assistant" and (
            msg.metadata.get(JOB_METADATA) == job.job_id
            or (job.kind == "message" and JOB_METADATA not in msg.metadata
                and msg.metadata.get(ROOT_METADATA) == job.root_job_id)
        )
    ]
    blocks = [block for msg in replies for block in msg.content]
    finished = {
        block.id for block in blocks if isinstance(block, ToolResultBlock)
        and block.state not in {ToolResultState.INTERRUPTED, ToolResultState.RUNNING}
    }
    return [
        block for block in blocks if isinstance(block, ToolCallBlock)
        and block.name == ASK_TOOL and block.id not in finished
    ]


class MailboxMiddleware(MiddlewareBase):
    """每次推理前接收本组来信并提交检查点。"""

    def __init__(
        self, bus: EventPublisher, store: MailboxStore, job: Job, state: AgentState,
        required_delivery_key: str | None = None, replay: list[ToolCallBlock] | None = None,
    ) -> None:
        self._bus = bus
        self._store = store
        self._job = job
        self._root_input = store.get_job(job.root_job_id).payload
        self._replay_assignments = replay or _interrupted_assignments(state, job)
        self._member = (
            MemberTurn(store, job, required_delivery_key)
            if job.is_member and required_delivery_key else None
        )

    def _bind(self, agent: "Agent") -> list[tuple[int, HintBlock]]:
        with conversation_transaction(self._store, self._job.conversation_id):
            mail = self._store.unread_mail(self._job)
            if mail:
                agent.state.append_context(agent.name, [letter for _, letter in mail])
            tag_reply(agent.state, self._job)
            self._store.bind_input(self._job, agent.state, [seq for seq, _ in mail])
            return mail

    async def on_reasoning(
        self,
        agent: "Agent",
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        if self._member and self._member.delivered:
            # 回信事务已提交，工具结果已经检查点保存。直接收尾，避免再次推理、投信或操作。
            yield AssistantMsg(
                name=agent.name, id=agent.state.reply_id, content=[], finished_reason=ReplyFinishedReason.COMPLETED,
            )
            return
        mail = []
        if not self._replay_assignments:
            # 重放时沿用已提交的输入，直到原分工调用移入新轮次再保存快照。
            mail = await run_storage(self._store, self._bind, agent)
        if mail:
            reply_id = agent.state.reply_id
            for _, letter in mail:
                await self._bus.emit("mail", {
                    "kind": "received",
                    "from": letter.source,
                    "brief": digest(letter_text(letter)),
                    "job_id": self._job.job_id,
                    "root_job_id": self._job.root_job_id,
                }, turn_id=self._job.turn_id)
                yield HintBlockEvent(
                    reply_id=reply_id,
                    block_id=letter.id,
                    source=letter.source,
                    hint=letter.hint,
                )
        async for event in next_handler(**input_kwargs):
            yield event
        if self._member:
            self._member.inspect_batch(agent.state)

    async def on_check_permission(
        self, agent: "Agent", input_kwargs: dict, next_handler: Callable,
    ) -> PermissionDecision:
        if self._member and self._member.is_premature(agent.state, input_kwargs["tool_call"]):
            return PermissionDecision(
                behavior=PermissionBehavior.DENY,
                message="追问必须单独调用。请先处理本批其他调用，再决定是否缺少信息。",
            )
        return await next_handler(**input_kwargs)

    async def on_model_call(self, agent: "Agent", input_kwargs: dict, next_handler: Callable):
        if self._replay_assignments:
            # 把已保存的调用移入当前回复，由框架按原参数重新执行并记下结果。
            calls = [ToolCallBlock(id=call.id, name=call.name, input=call.input) for call in self._replay_assignments]
            self._replay_assignments = []
            ids = {call.id for call in calls}
            for msg in agent.state.context:
                msg.content[:] = [
                    block for block in msg.content
                    if not isinstance(block, (ToolCallBlock, ToolResultBlock)) or block.id not in ids
                ]
            return ChatResponse(content=calls, is_last=True)
        messages = self._current_messages(agent, input_kwargs["messages"][0])
        messages = await run_storage(self._store, self._restore_mail, agent, messages)
        model_input = {**input_kwargs, "messages": self._without_orphan_calls(agent.state, messages)}
        return await next_handler(**model_input)

    def _current_messages(self, agent: "Agent", system: Msg) -> list[Msg]:
        # 框架注入的 summary 没有任务标识。只读取原始状态，历史和摘要统一由上下文层注入。
        messages = [system]
        for msg in agent.state.context:
            root = msg.metadata.get(ROOT_METADATA)
            reply_job = msg.metadata.get(JOB_METADATA)
            # 同一角色串行处理多项分工。历史收尾文字、来信与工具回执都不属于新分工。
            if (self._job.is_member and msg.role == "assistant"
                    and msg.id not in {agent.state.reply_id, self._job.reply_id}
                    and reply_job != self._job.job_id):
                continue
            if msg.role == "system":
                continue
            if msg.id == agent.state.reply_id or root == self._job.root_job_id:
                messages.append(msg)
            elif self._root_input.get("legacy") and root is None:
                messages.append(msg)
        return messages

    def _restore_mail(self, agent: "Agent", messages: list[Msg]) -> list[Msg]:
        # 上下文压缩后，原请求和已确认来信仍可从持久任务和信箱读回。
        current_user = next((i for i, msg in enumerate(messages) if
                             msg.role == "user" and msg.metadata.get(ROOT_METADATA) == self._job.root_job_id), None)
        boundary = current_user + 1 if current_user is not None else next((
            i for i, msg in enumerate(messages)
            if msg.id == agent.state.reply_id or msg.metadata.get(ROOT_METADATA) == self._job.root_job_id
        ), len(messages))
        if (current_user is None and self._job.actor_session_key == self._job.conversation_id
                and self._root_input.get("text")):
            messages.insert(boundary, UserMsg("user", self._root_input["text"]))
            boundary += 1
        letters = {letter.id: letter for letter in self._store.received_mail(self._job)}
        hint_ids = {block.id for msg in messages for block in msg.content if isinstance(block, HintBlock)}
        missing = [letter for letter in letters.values() if letter.id not in hint_ids]
        if missing:
            messages.insert(boundary, AssistantMsg(agent.name, missing))
        # 模型适配器可能只传 hint 正文，应用的发件人字段需要写入正文。
        target = (self._job.payload.get("targets") or self._job.payload.get("target")) if self._job.is_member else None
        scope = ("\n本次分工的操作目标仅限于 " + json.dumps(target, ensure_ascii=False)) if target else ""
        model_letters = {
            key: letter.model_copy(update={"hint": f"信箱来信（发件人：{letter.source}）\n{letter_text(letter)}{scope}"})
            for key, letter in letters.items() if letter.source
        }
        return [
            msg.model_copy(update={"content": [
                model_letters.get(block.id, block) if isinstance(block, HintBlock) else block
                for block in msg.content
            ]})
            for msg in messages
        ]

    @staticmethod
    def _without_orphan_calls(state: AgentState, messages: list[Msg]) -> list[Msg]:
        # 新一轮重试时，旧工具调用如果没有对应结果，不再传给模型。
        result_ids = {
            block.id for msg in messages for block in msg.content if isinstance(block, ToolResultBlock)
        }
        scoped = []
        for msg in messages:
            if msg.id != state.reply_id and any(
                isinstance(block, ToolCallBlock) and block.id not in result_ids for block in msg.content
            ):
                content = [
                    block for block in msg.content
                    if not isinstance(block, ToolCallBlock) or block.id in result_ids
                ]
                if content:
                    scoped.append(msg.model_copy(update={"content": content}))
            else:
                scoped.append(msg)
        return scoped
