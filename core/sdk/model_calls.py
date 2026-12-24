"""模型调用边界。规范化结构化决定，记录终止状态，不保存原始模型请求。"""

import asyncio
import re
from collections.abc import Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from time import monotonic, time
from typing import ClassVar, TypeVar
from uuid import uuid4

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.event import ModelCallEndEvent, ModelCallStartEvent
from agentscope.exception import StructuredOutputError
from agentscope.message import Msg, ThinkingBlock
from agentscope.model import ChatModelBase, FinishedReason
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason
from pydantic import BaseModel, ValidationError, model_validator

from core.contracts.jobs import Job
from core.contracts.tracing import TraceWriter
from core.contracts.work import run_storage


class ActionDecision(BaseModel):
    """模型选择动作，程序只读取该动作获准使用的参数。"""

    payloads: ClassVar[dict[str, str | None]]
    optional_payloads: ClassVar[dict[str, tuple[str, ...]]] = {}

    @property
    def trace_action(self) -> str | None:
        """默认不披露决定内容。具体决策可以选择公开已校验的动作枚举。"""
        return None

    @model_validator(mode="before")
    @classmethod
    def select_payload(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        action = data.get("action")
        if not isinstance(action, str) or action not in cls.payloads:
            raise ValueError("未知的决策动作。")
        # 附带的评语或重复计划不能变成写操作。真实的澄清请求不能被静默忽略。
        if action != "clarify" and data.get("clarification") is not None:
            raise ValueError("决策同时包含待澄清的问题。")
        field = cls.payloads[action]
        if field is None:
            return {"action": action}
        if data.get(field) is None:
            raise ValueError(f"所选动作缺少 {field}。")
        extra = {key: data[key] for key in cls.optional_payloads.get(action, ()) if key in data}
        return {"action": action, field: data[field], **extra}


class ModelCallError(RuntimeError):
    """可向用户展示的阶段性错误，不包含模型原文或供应商异常。"""


_FAILURES = {
    FinishedReason.LENGTH: "输出达到长度上限，内容不完整",
    FinishedReason.CONTENT_FILTER: "模型服务中止了输出（内容过滤）",
    FinishedReason.INTERRUPTED: "模型输出中断",
}


class ModelTrace:
    """追踪单个 Agent 的连续推理轮次，仅持有公开的模型标识和计时信息。"""

    def __init__(self, store: TraceWriter, job: Job, stage: str, model: ChatModelBase | str):
        self._store = store
        self._job = job
        self._stage = stage
        name = model if isinstance(model, str) else model.model
        self._model = name if re.fullmatch(r"(?!sk-)[\w./:-]{1,120}", name) else "未知模型"
        self._round = 0
        self._span: str | None = None
        self._started = 0.0
        self._attempt: dict[str, str | int] = {}

    def begin(self, *, correction: ModelCallEndEvent | None = None) -> None:
        """只关联 SDK 在同一次结构化调用中发起的纠正，不按名称或轮数猜测。"""
        previous = self._span
        if self._span:
            self.fail("ValidationError" if correction is not None else "Interrupted", usage=correction)
        self._round += 1
        self._span = f"model:{uuid4().hex}"
        self._started = monotonic()
        self._attempt = {"model": self._model, "round": self._round}
        if correction is not None and previous:
            self._attempt["retry_of"] = previous
        self._store.record_trace(
            self._job, "model_start", f"{self._stage} · 开始推理", name=self._stage,
            key=f"{self._span}:start", span_id=self._span, status="running", timestamp=time(),
            attributes=self._attempt,
        )

    def end(
        self, reason: FinishedReason | str, input_tokens: int = 0, output_tokens: int = 0, *,
        action: str | None = None,
    ) -> None:
        complete = reason == FinishedReason.COMPLETED
        label = str(reason) if complete or reason in _FAILURES else "unknown"
        detail = {"finish_reason": label}
        if complete and action:
            detail["action"] = action
        self._finish(
            "succeeded" if complete else "failed", label, input_tokens, output_tokens, **detail,
        )
        if not complete:
            raise ModelCallError(f"{self._stage}未完成，{_FAILURES.get(reason, '模型未正常结束')}。")

    def fail(self, category: str, *, usage: ModelCallEndEvent | None = None) -> None:
        """只接受错误类别，忽略异常正文。已记录终态时不重复关闭。"""
        category = category if re.fullmatch(r"[A-Za-z_]\w{0,79}", category) else "Error"
        status = "cancelled" if category == "CancelledError" else "failed"
        self._finish(
            status, category, usage.input_tokens if usage else 0, usage.output_tokens if usage else 0,
            error_type=category,
        )

    def _finish(self, status: str, label: str, inputs: int, outputs: int, **detail: str) -> None:
        if not self._span:
            return
        span, self._span = self._span, None
        duration = round((monotonic() - self._started) * 1000, 2)
        # SDK 也为本地路由生成起止事件。不能据此断言供应商收到请求，或将缺失用量视作精确零值。
        reported = bool(inputs or outputs)
        usage = {"input_tokens": inputs, "output_tokens": outputs} if reported else {}
        text = f"输入 {inputs} / 输出 {outputs} tokens" if reported else "未报告用量（含本地路由）"
        self._store.record_trace(
            self._job, "model_call", f"{label} · {text} · 耗时 {duration / 1000:.2f} 秒",
            name=self._stage, key=f"{span}:end", span_id=span, status=status, duration_ms=duration, timestamp=time(),
            attributes={**self._attempt, "usage_reported": reported, **usage, **detail},
        )


Decision = TypeVar("Decision", bound=BaseModel)
Result = TypeVar("Result")


@dataclass(frozen=True)
class StatelessAgent:
    """可复用的角色定义。每次调用独占一次性上下文，不注册信箱、业务工具或持久记忆。"""

    name: str
    prompt: str

    def _create(self, model: ChatModelBase, inputs: Sequence[Msg], *, structured: bool) -> Agent:
        # 只复制调用者挑选的消息。规划时可能包含已经配对的澄清调用和结果，
        # 这些历史块属于上下文，不能作为新的可执行输入重新提交。
        context = []
        for msg in inputs:
            copy = msg.model_copy(deep=True)
            copy.content = [block for block in copy.content if not isinstance(block, ThinkingBlock)]
            if copy.content:
                context.append(copy)
        state = AgentState(context=context)
        return Agent(
            name=self.name, system_prompt=self.prompt, model=model, state=state,
            injection_config=InjectionConfig(inject_runtime_state=False),
            context_config=ContextConfig(compression_tool_enabled=False),
            react_config=ReActConfig(
                # 直接进入强制输出，首次校验失败时允许带着格式反馈纠正一次。
                max_iters=0 if structured else 1, structured_output_grace_iters=2,
                interruption_raise_cancelled_error=True,
            ),
        )

    async def text(
        self, model: ChatModelBase, inputs: Sequence[Msg], *, trace: ModelTrace | None = None,
    ) -> str:
        agent = self._create(model, inputs, structured=False)
        if trace is None:
            return self._text(await agent.reply())
        return await self._invoke(agent, self._text, trace)

    def _text(self, reply: Msg) -> str:
        if reply.finished_reason != ReplyFinishedReason.COMPLETED:
            raise ModelCallError(f"{self.name}未正常完成。")
        return reply.get_text_content()

    async def run(
        self, model: ChatModelBase, inputs: Sequence[Msg], schema: type[Decision],
        *, on_completion: Callable[[ModelCallEndEvent], None] | None = None, trace: ModelTrace | None = None,
    ) -> Decision:
        agent = self._create(model, inputs, structured=True)
        return await self._invoke(
            agent, lambda reply: schema.model_validate(reply.structured_output), trace, schema, on_completion,
        )

    async def _invoke(
        self, agent: Agent, decode: Callable[[Msg], Result], trace: ModelTrace | None,
        schema: type[BaseModel] | None = None, on_completion: Callable[[ModelCallEndEvent], None] | None = None,
    ) -> Result:
        reply = pending = None
        try:
            async with aclosing(agent.reply_stream(structured_schema=schema, yield_final_msg=True)) as events:
                async for event in events:
                    if isinstance(event, ModelCallStartEvent) and trace:
                        # 结构化校验晚于 SDK 的结束事件。可识别自动纠正，但没有具体字段错误。
                        if pending is not None and schema is None:
                            await run_storage(
                                trace._store, trace.end, pending.finished_reason, pending.input_tokens, pending.output_tokens,
                            )
                        await run_storage(trace._store, trace.begin, correction=pending if schema is not None else None)
                        pending = None
                    elif isinstance(event, ModelCallEndEvent):
                        pending = event
                        if on_completion:
                            on_completion(event)
                        if event.finished_reason != FinishedReason.COMPLETED:
                            if trace:
                                await run_storage(
                                    trace._store, trace.end, event.finished_reason, event.input_tokens, event.output_tokens,
                                )
                            raise ModelCallError(f"{self.name}未正常完成。")
                    elif isinstance(event, Msg):
                        reply = event
            if reply is None:
                raise ModelCallError(f"{self.name}缺少输出。")
            result = decode(reply)
        except (Exception, asyncio.CancelledError) as error:
            if trace:
                cause = error.__cause__ if isinstance(error, StructuredOutputError) else None
                await run_storage(trace._store, trace.fail, type(cause or error).__name__, usage=pending)
            raise
        if trace and pending:
            action = result.trace_action if isinstance(result, ActionDecision) else None
            await run_storage(
                trace._store, trace.end, pending.finished_reason, pending.input_tokens, pending.output_tokens, action=action,
            )
        return result


async def decide(
    model: ChatModelBase, messages: list[Msg], schema: type[Decision], *,
    stage: str, store: TraceWriter, job: Job,
) -> Decision:
    if not messages or messages[0].role != "system":
        raise ValueError("独立判断需要明确的角色指令。")
    agent = StatelessAgent(stage, messages[0].get_text_content())
    try:
        return await agent.run(model, messages[1:], schema, trace=ModelTrace(store, job, stage, model))
    except (ValidationError, StructuredOutputError):
        raise ModelCallError(f"Leader 的{stage}结果格式无效，未执行本次决定。") from None
