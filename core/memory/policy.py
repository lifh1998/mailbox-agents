"""读写策略不依赖模型、业务或数据库实现。"""

import unicodedata
from hashlib import sha256
from time import time

from core.domain.disclosure import is_sensitive
from core.domain.memory import MAX_CONTENT, MAX_KEY, Memory, MemoryDraft, MemoryValidationError, normalize


def checked_text(value: str, maximum: int = MAX_CONTENT) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum:
        raise MemoryValidationError(f"请输入 1 至 {maximum} 个字符。")
    text = value.strip()
    if any(unicodedata.category(c) in {"Cs", "Cf", "Cc"} and c not in "\n\t\r" for c in text):
        raise MemoryValidationError("文本包含不可见控制字符。")
    if is_sensitive(text):
        raise MemoryValidationError("内容可能包含凭据，请移除敏感信息。")
    return text


def default_key(content: str) -> str:
    """缺省主题只对同一内容去重，不推测两条自然语言要求是否冲突。"""
    return "note-" + sha256(normalize(content).encode("utf-8")).hexdigest()[:24]


def make_draft(
    config: Memory, *, role_id: str, key: str, content: str, category: str, importance: float,
) -> MemoryDraft:
    topic = normalize(checked_text(key, MAX_KEY))
    text = checked_text(content)
    if is_sensitive(f"{topic}\n{text}"):
        raise MemoryValidationError("主题和正文组合后可能包含凭据，请移除敏感信息。")
    if not isinstance(category, str):
        raise MemoryValidationError("未知的记忆类别。")
    days = config.retention_days(category)
    expires_at = time() + days * 86400 if days else None
    return MemoryDraft(role_id, topic, text, category, importance, expires_at)
