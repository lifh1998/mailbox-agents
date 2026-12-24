"""压缩预算以实际投影后的消息和工具为准，任何情况下都不拆开调用和回执。"""

from dataclasses import dataclass

from agentscope.agent import ContextConfig
from agentscope.message import (
    HintBlock,
    Msg,
    TextBlock,
    ToolCallBlock,
    ToolCallState,
    ToolResultBlock,
    ToolResultState,
    UserMsg,
)
from agentscope.model import ChatModelBase

from .projection import work_key


@dataclass(frozen=True)
class Material:
    key: str
    record: dict


def materials(messages: list[Msg], letters: set[str], protected: frozenset[str]) -> list[Material]:
    """仅接收已限定范围的消息。审批、澄清、运行时提示和未完成调用不进入摘要。"""
    items = []
    for msg in messages:
        if msg.role != "assistant":
            continue
        calls = {b.id: b for b in msg.content if isinstance(b, ToolCallBlock)}
        for block in msg.content:
            if isinstance(block, HintBlock) and block.id in letters and isinstance(block.hint, str):
                items.append(Material(work_key(msg, block), {"来源": block.source, "来信": block.hint}))
            if not isinstance(block, ToolResultBlock) or block.state != ToolResultState.SUCCESS:
                continue
            call = calls.get(block.id)
            if (not call or call.name != block.name or call.name in protected
                    or call.state != ToolCallState.FINISHED):
                continue
            output = block.output
            if not isinstance(output, str):
                if not all(isinstance(b, TextBlock) for b in output):
                    continue
                output = "\n".join(b.text for b in output)
            items.append(Material(work_key(msg, block), {"工具": call.name, "参数": call.input, "结果": output}))
    return items


@dataclass(frozen=True)
class ContextBudget:
    model: ChatModelBase
    config: ContextConfig

    async def usage(self, messages: list[Msg], tools: list[dict]) -> float:
        tokens = await self.model.count_tokens(messages, tools)
        return tokens / self.model.context_size

    async def older(self, items: list[Material], *, manual: bool) -> list[Material]:
        """按最近资料所占预算划分。主动压缩时也保留最新一项供下一步核对。"""
        if manual:
            return items[:-1]
        remaining = self.config.reserve_ratio * self.model.context_size
        for index in range(len(items) - 1, -1, -1):
            remaining -= await self.model.count_tokens([UserMsg("user", str(items[index].record))], [])
            if remaining < 0:
                return items[:index + 1]
        return []
