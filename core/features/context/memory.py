"""把检索结果作为临时背景传入模型，不写回历史、阶段摘要或业务凭据。"""

from typing import TYPE_CHECKING

from agentscope.message import Msg, UserMsg
from agentscope.model import ChatModelBase

from core.contracts.jobs import JobStopped

if TYPE_CHECKING:
    from core.features.memory.service import MemorySession


async def inject_background(
    memory: "MemorySession | None", query: str, model: ChatModelBase, messages: list[Msg],
    tools: list[dict] | None = None, *, trigger_ratio: float = 0.8,
) -> list[Msg]:
    if not memory or not memory.config.auto_recall or not query or not query.strip():
        return messages

    async def count_tokens(text: str) -> int:
        block = UserMsg("user", text)
        size = await model.count_tokens([block], [])
        if size <= memory.config.token_budget:
            # 在最后一次权限复核前完成整轮预算估算。背景不能挤占分工和审批断点。
            projected = [messages[0], block, *messages[1:]]
            if await model.count_tokens(projected, tools or []) >= model.context_size * trigger_ratio:
                return memory.config.token_budget + 1
        return size

    try:
        background = await memory.background(query, count_tokens)
        if background:
            return [messages[0], UserMsg("user", background), *messages[1:]]
    except JobStopped:
        raise
    except Exception:
        # 检索和预算估算都属于可选路径，失败时保留原请求。
        pass
    return messages
