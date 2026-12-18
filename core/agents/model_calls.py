"""模型调用边界。规范化结构化决定，记录终止状态，不保存原始模型请求。"""

from collections.abc import Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from time import monotonic
from typing import ClassVar, TypeVar

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.event import ModelCallEndEvent
from agentscope.exception import StructuredOutputError
from agentscope.message import Msg, ThinkingBlock
from agentscope.model import ChatModelBase, FinishedReason
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason
from pydantic import BaseModel, ValidationError, model_validator

from core.domain.jobs import Job
from core.ports.storage import Storage


class ActionDecision(BaseModel):
    """模型选择动作，程序只读取该动作获准使用的参数。"""

    payloads: ClassVar[dict[str, str | None]]
    optional_payloads: ClassVar[dict[str, tuple[str, ...]]] = {}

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


def record_completion(
    store: Storage, job: Job, stage: str, started: float, reason: FinishedReason | str,
    input_tokens: int = 0, output_tokens: int = 0,
) -> None:
    # 路由中间件还会返回本地生成的工具调用和进度提示，不能把它们计入模型用量。
    if input_tokens or output_tokens or reason != FinishedReason.COMPLETED:
        store.record_model_call(
            job, stage, f"{reason} · 输入 {input_tokens} / 输出 {output_tokens} tokens"
            f" · 耗时 {monotonic() - started:.2f} 秒",
        )
    if reason != FinishedReason.COMPLETED:
        raise ModelCallError(f"{stage}未完成，{_FAILURES.get(reason, '模型未正常结束')}。")


Decision = TypeVar("Decision", bound=BaseModel)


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

    async def text(self, model: ChatModelBase, inputs: Sequence[Msg]) -> str:
        agent = self._create(model, inputs, structured=False)
        reply = await agent.reply()
        if reply.finished_reason != ReplyFinishedReason.COMPLETED:
            raise ModelCallError(f"{self.name}未正常完成。")
        return reply.get_text_content()

    async def run(
        self, model: ChatModelBase, inputs: Sequence[Msg], schema: type[Decision],
        *, on_completion: Callable[[ModelCallEndEvent], None] | None = None,
    ) -> Decision:
        agent = self._create(model, inputs, structured=True)
        output = None
        async with aclosing(agent.reply_stream(structured_schema=schema, yield_final_msg=True)) as events:
            async for event in events:
                if isinstance(event, ModelCallEndEvent):
                    if on_completion:
                        on_completion(event)
                    if event.finished_reason != FinishedReason.COMPLETED:
                        raise ModelCallError(f"{self.name}未正常完成。")
                elif isinstance(event, Msg):
                    output = event.structured_output
        return schema.model_validate(output)


async def decide(
    model: ChatModelBase, messages: list[Msg], schema: type[Decision], *,
    stage: str, store: Storage, job: Job,
) -> Decision:
    started = monotonic()
    if not messages or messages[0].role != "system":
        raise ValueError("独立判断需要明确的角色指令。")
    agent = StatelessAgent(stage, messages[0].get_text_content())

    def completed(event: ModelCallEndEvent) -> None:
        nonlocal started
        record_completion(
            store, job, stage, started, event.finished_reason, event.input_tokens, event.output_tokens,
        )
        started = monotonic()

    try:
        return await agent.run(model, messages[1:], schema, on_completion=completed)
    except (ValidationError, StructuredOutputError) as error:
        # 只记录错误类别，避免把校验错误中的原始输入写入日志。
        cause = error.__cause__ or error
        category = type(cause).__name__
        if isinstance(cause, ValidationError):
            category += " " + ", ".join(e["type"] for e in cause.errors(include_input=False)[:3])
        store.record_model_call(job, stage, f"{schema.__name__} · {category} · 耗时 {monotonic() - started:.2f} 秒")
        raise ModelCallError(f"Leader 的{stage}结果格式无效，未执行本次决定。") from None
