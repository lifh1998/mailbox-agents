"""从 SDK 工具的实际执行边界计时，按回复与调用标识关联并发工具。"""

from collections.abc import AsyncGenerator, Callable
from time import monotonic, time

from agentscope.agent import Agent
from agentscope.event import ToolResultEndEvent, ToolResultStartEvent
from agentscope.message import ToolCallBlock, ToolResultBlock
from agentscope.middleware import MiddlewareBase
from agentscope.state import AgentState
from agentscope.tool import ToolResponse

from core.agents.messages import visible_block
from core.domain.jobs import Job
from core.domain.tracing import tool_span
from core.ports.storage import TraceWriter


class ToolTrace(MiddlewareBase):
    """并行工具在执行协程内计时。权限拒绝、外部工具等绕过 acting 的路径由事件流补齐。"""

    def __init__(self, store: TraceWriter, job: Job):
        self._store = store
        self._job = job
        self._active: dict[str, tuple[str, float]] = {}
        self._finished: set[str] = set()

    async def on_acting(self, agent: Agent, input_kwargs: dict, next_handler: Callable) -> AsyncGenerator:
        # SDK 并发模式先把事件放入队列，消费队列时实际调用可能早已结束。
        call = input_kwargs["tool_call"]
        reply_id = agent.state.reply_id
        self._record(agent.state, reply_id, call.id, call.name)
        async for chunk in next_handler(**input_kwargs):
            yield chunk
            if isinstance(chunk, ToolResponse):
                # SDK 已保存处理过的结果，内层检查点尚未提交。
                self._record(agent.state, reply_id, call.id)

    def observe(self, event: ToolResultStartEvent | ToolResultEndEvent, state: AgentState) -> None:
        name = event.tool_call_name if isinstance(event, ToolResultStartEvent) else None
        self._record(state, event.reply_id, event.tool_call_id, name)

    def _record(self, state: AgentState, reply_id: str, call_id: str, name: str | None = None) -> None:
        span = tool_span(reply_id, call_id)
        starting = name is not None
        if span in self._finished or (starting and span in self._active):
            return
        at, tick = time(), monotonic()
        reply = state.get_reply_message()
        # 使用 SDK 已组装、经大结果中间件处理过的消息，避免暂存流式原文或单独复制文件。
        if reply and reply.id == reply_id:
            block_type = ToolCallBlock if starting else ToolResultBlock
            block = next((b for b in reversed(reply.content) if isinstance(b, block_type) and b.id == call_id), None)
            if item := visible_block(reply.id, block):
                item.options["timestamp"] = at
                if not starting and span in self._active:
                    item.options["duration_ms"] = (tick - self._active[span][1]) * 1000
                self._store.record_trace(self._job, item.kind, item.content, **item.options)
        if name is not None:
            self._active[span] = (name, tick)
            self._store.record_trace(
                self._job, "tool_start", "开始执行工具", name=name, span_id=span,
                key=f"invoke:{self._job.turn_id}:{self._job.attempts}:{span}", status="running",
                attributes={"tool_call_id": call_id}, timestamp=at,
            )
        else:
            self._active.pop(span, None)
            self._finished.add(span)

    def fail(self, category: str) -> None:
        for span, (name, started) in self._active.items():
            self._store.record_trace(
                self._job, "tool_error", "执行中断，未收到工具结束事件。", name=name, span_id=span,
                key=f"aborted:{self._job.turn_id}:{self._job.attempts}:{span}", status="interrupted",
                duration_ms=(monotonic() - started) * 1000, attributes={"error_type": category},
            )
        self._active.clear()
