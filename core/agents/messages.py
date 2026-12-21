"""消息正文、摘要与公开日志的凭据脱敏。"""

from dataclasses import dataclass

from agentscope.message import HintBlock, TextBlock, ToolCallBlock, ToolResultBlock, ToolResultState

from core.domain.disclosure import public_text as public_text
from core.domain.disclosure import public_tool_input
from core.domain.memory import MEMORY_TOOLS
from core.domain.tracing import TraceOptions, tool_span

BRIEF_LIMIT = 80


def letter_text(block: HintBlock) -> str:
    """抽取 hint 的纯文本。hint 允许是 str 或内容块列表（官方格式），
    本项目投递时总是 str，列表分支覆盖另一种合法形态。"""
    if isinstance(block.hint, str):
        return block.hint
    return "\n".join(b.text for b in block.hint if isinstance(b, TextBlock))


def digest(text: str) -> str:
    """mail 事件用的单行摘要。"""
    flat = text.replace("\n", " ")
    return flat if len(flat) <= BRIEF_LIMIT else flat[:BRIEF_LIMIT] + "…"


@dataclass(frozen=True)
class BlockEvent:
    kind: str
    content: str
    options: TraceOptions


def visible_block(reply_id: str, block: object) -> BlockEvent | None:
    """实时采集和检查点补录共用投影与幂等键。只提取允许公开的块。"""
    if not isinstance(block, (TextBlock, ToolCallBlock, ToolResultBlock)):
        return None
    options: TraceOptions = {"key": f"{reply_id}:{block.type}:{block.id}"}
    if isinstance(block, TextBlock):
        return BlockEvent("text", block.text, options) if block.text else None
    options.update(name=block.name, span_id=tool_span(reply_id, block.id), attributes={"tool_call_id": block.id})
    if isinstance(block, ToolCallBlock):
        return BlockEvent("tool_call", public_tool_input(block.name, block.input), options)
    if block.state == ToolResultState.RUNNING:
        return None
    options["status"] = str(block.state)
    if block.name in MEMORY_TOOLS:
        return BlockEvent("tool_result", str(block.state), options)
    output = block.output
    if not isinstance(output, str):
        output = "\n".join(b.text for b in output if isinstance(b, TextBlock))
    return BlockEvent("tool_result", f"{block.state}\n{output}", options)
