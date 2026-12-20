"""统一提供工作空间的脱敏文本视图，适用于日志、只读工具、下载和隔离计算。"""

import json
import re

from .memory import MEMORY_TOOLS
from .result_query import ResultDocument

SENSITIVE_FIELDS = re.compile(
    r'(?i)(["\x27]?(?:api[_-]?key|password|authorization|(?:access_|refresh_)?token|secret|cookie)'
    r'["\x27]?\s*[:=]\s*)("[^"]*"|\x27[^\x27]*\x27|(?:bearer\s+)?[^\s,}]+)'
)


def public_tool_input(name: str, arguments: str) -> str:
    """历史只记录程序、文件正文的大小，避免把参数副本长期保存在任务日志中。"""
    if name in MEMORY_TOOLS:
        return "{}"
    hidden = {"execute_python": "code", "write_file": "content"}.get(name)
    if not hidden:
        return arguments
    try:
        args = json.loads(arguments)
    except (ValueError, TypeError, RecursionError):
        return "{}"
    if not isinstance(args, dict):
        return "{}"
    public = {k: args[k] for k in ("scope", "name", "output_name", "files") if k in args}
    if isinstance(args.get(hidden), str):
        public[f"{hidden}_bytes"] = len(args[hidden].encode("utf-8", "replace"))
    return json.dumps(public, ensure_ascii=False)


def public_text(value: str) -> str:
    value = SENSITIVE_FIELDS.sub(r'\1"***"', value)
    return re.sub(r"(?i)\bbearer\s+\S+", "Bearer ***", value)


_FIELD = r"(?:api[_-]?key|password|authorization|(?:access_|refresh_)?token|secret|cookie)"
_PRIVATE = re.compile(_FIELD, re.I)
_INLINE_SECRET = re.compile(rf"(?<!\w){_FIELD}[\"']?\s*[:=]", re.I)


def _redact(value):
    if isinstance(value, dict):
        return {k: "***" if _PRIVATE.fullmatch(k) else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        # 嵌套为字符串的凭据或畸形 JSON 不能安全定位值边界，保守掩码整段。
        return "***" if _INLINE_SECRET.search(value) else public_text(value)
    return value


def public_document(text: str) -> ResultDocument:
    """先掩码再分页，以免从字段中段读取时绕开日志和预览的凭据掩码。"""
    return ResultDocument.parse(text, transform=_redact)
