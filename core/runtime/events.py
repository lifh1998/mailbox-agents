"""将单次执行的 SDK 活动转换为可订阅事件和可追溯的模型调用记录。"""

import logging
from collections.abc import Callable
from time import monotonic

from agentscope.event import (
    ModelCallEndEvent,
    ModelCallStartEvent,
    ReplyStartEvent,
    RequireUserConfirmEvent,
    TextBlockDeltaEvent,
    TextBlockStartEvent,
    ToolCallStartEvent,
)

from core.agents.approval import describe_approval, save_approval_copy
from core.agents.configuration import AgentConfiguration
from core.agents.mailbox.tools import require_deliveries
from core.agents.model_calls import record_completion
from core.domain.jobs import Job
from core.ports.bus import ConversationBus
from core.ports.storage import Storage

logger = logging.getLogger(__name__)


class TurnEvents:
    """每个执行轮次独享计时与标识，可以安全地并发推送不同角色的进度。"""

    def __init__(self, job: Job, store: Storage, bus: ConversationBus, snapshot: Callable[[str], dict]) -> None:
        self.job = job
        self.store = store
        self.bus = bus
        self.snapshot = snapshot
        self.name = job.actor_session_key or job.conversation_id
        self._stamp = {"turn_id": job.turn_id, "job_id": job.job_id, "root_job_id": job.root_job_id}
        self._model_started = monotonic()

    async def emit(self, event_type: str, data: dict) -> None:
        await self.bus.emit(event_type, data, agent=self.name, **self._stamp)

    async def observe(self, event: object, config: AgentConfiguration) -> None:
        job = self.job
        if isinstance(event, ReplyStartEvent):
            await self.emit("activity", {"kind": "agent_start", "name": self.name})
        elif isinstance(event, ModelCallStartEvent):
            self._model_started = monotonic()
            # 首步确定的分工必须先落库，才能让模型继续对用户汇报。
            require_deliveries(self.store, job, config.required_mail)
        elif isinstance(event, ModelCallEndEvent):
            # 供应商可能中止了输出，但框架仍然正常结束该轮回复。
            record_completion(
                self.store, job, "汇总" if job.kind == "summary" else "执行回复",
                self._model_started, event.finished_reason, event.input_tokens, event.output_tokens,
            )
        elif isinstance(event, ToolCallStartEvent):
            logger.info("Agent tool starting job=%s turn=%s tool_call=%s tool=%s",
                        job.job_id, job.turn_id, event.tool_call_id, event.tool_call_name)
            await self.emit("activity", {"kind": "tool", "tool": event.tool_call_name})
        elif config.stream_answer and isinstance(event, TextBlockDeltaEvent):
            await self.bus.answer_delta(event.delta, agent=self.name, **self._stamp)
        elif not config.stream_answer and isinstance(event, TextBlockStartEvent):
            await self.emit("activity", {"kind": "progress"})

    async def approval(self, config: AgentConfiguration, event: RequireUserConfirmEvent) -> None:
        if card := await self._approval_card(config, event):
            await self.emit("approval", card)

    async def _approval_card(
        self, config: AgentConfiguration, event: RequireUserConfirmEvent,
    ) -> dict | None:
        job = self.job
        call = event.tool_calls[0]
        pending = self.snapshot(job.conversation_id).get("pending") or {}
        if pending.get("tool_call_id", call.id) != call.id or pending.get("reply_id", event.reply_id) != event.reply_id:
            return None
        if pending.get("plans") and call.name in config.approval_descriptions:
            root = self.store.get_job(job.root_job_id)
            copy = await describe_approval(
                config.model, request=root.payload.get("text", ""), actor=config.name,
                actions={call.name: config.approval_descriptions[call.name]}, preview=pending["plans"],
            )
            if copy:
                save_approval_copy(self.store, job, event.reply_id, call.id, copy)
            pending = self.snapshot(job.conversation_id).get("pending")
            if not pending or pending["reply_id"] != event.reply_id or pending["tool_call_id"] != call.id:
                return None
        return {**pending, "reply_id": event.reply_id, "tool_call_id": call.id}
