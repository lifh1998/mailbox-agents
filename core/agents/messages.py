"""消息正文、摘要与公开日志的凭据脱敏。"""

from agentscope.message import HintBlock, TextBlock

from core.domain.disclosure import public_text as public_text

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
