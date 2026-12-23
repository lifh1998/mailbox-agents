"""按 SDK 事件流的完成边界保存角色状态。"""

from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import TYPE_CHECKING

from agentscope.middleware import MiddlewareBase
from agentscope.state import AgentState

if TYPE_CHECKING:
    from agentscope.agent import Agent


class CheckpointMiddleware(MiddlewareBase):
    """仅在中间件的下游事件流正常结束时保存检查点。"""

    def __init__(self, save: Callable[[AgentState], Awaitable[None]]) -> None:
        self._save = save

    async def on_reasoning(
        self,
        agent: "Agent",
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        async for event in next_handler(**input_kwargs):
            yield event
        await self._save(agent.state)

    async def on_acting(
        self,
        agent: "Agent",
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        async for event in next_handler(**input_kwargs):
            yield event
        # 框架收到最后一次 yield 的 ToolResponse 后先登记结果，再继续执行到这里。
        await self._save(agent.state)
