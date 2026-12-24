"""工作空间的日志与模型读取复用同一份脱敏视图。"""

from core.contracts.redaction import redact

from .query import ResultDocument


def public_document(text: str) -> ResultDocument:
    """先掩码再分页，以免从字段中段读取时绕开日志和预览的凭据掩码。"""
    return ResultDocument.parse(text, transform=redact)
