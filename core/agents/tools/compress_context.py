"""Leader 的本地压缩工具。结构化决策和普通推理使用同一工具调用路径。"""

from collections.abc import Awaitable, Callable
from uuid import uuid4

from agentscope.message import ToolCallBlock
from agentscope.model import ChatResponse
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

COMPRESS_TOOL = "compress_context"


def compression_tool(run: Callable[[], Awaitable[str]]) -> FunctionTool:
    async def compress_context() -> str:
        """阶段资料冗长或用户要求精简上下文时单独调用一次。归纳较早的问答和资料，保留最近依据。"""
        return await run()

    return FunctionTool(
        compress_context, name=COMPRESS_TOOL, is_concurrency_safe=False,
        permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="整理当前会话上下文"),
    )


def compression_call() -> ChatResponse:
    call = ToolCallBlock(id=uuid4().hex, name=COMPRESS_TOOL, input="{}")
    return ChatResponse(content=[call], is_last=True)
