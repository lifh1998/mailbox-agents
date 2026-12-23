"""对已授权的候选融合字面与语义证据，不缓存跨请求的正文。"""

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from time import time
from typing import TypeVar

from core.domain.memory import MemoryEntry, normalize
from core.domain.memory_history import HistoryPassage
from core.ports.memory import MemoryEncoder
from core.ports.memory_usage import USAGE_WINDOW, UsageHistory

from .policy import default_key

_Candidate = TypeVar("_Candidate", MemoryEntry, HistoryPassage)
_WORDS = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+")
_MONTH = 30 * 86400


def _visit_bonus(visits: Sequence[float], now: float) -> float:
    """每个根任务至多贡献一次。访问影响每月减半，总加分不超过 0.04。"""
    weight = sum(2 ** (-max(0, now - at) / _MONTH) for at in visits[:USAGE_WINDOW])
    return 0.04 * weight / USAGE_WINDOW


def _terms(text: str) -> set[str]:
    words = set()
    for word in _WORDS.findall(text):
        if word.isascii() or len(word) <= 2:
            words.add(word)
        else:
            words.update(word[i:i + 2] for i in range(len(word) - 1))
    return words


def _identifiers(terms: set[str]) -> set[str]:
    return {word for word in terms if any(c.isdigit() for c in word) and any(c.isalpha() for c in word)}


class CharacterEncoder:
    """字符三元组频次向量。适合短文本的近似字面匹配，可替换为本地语义编码器。"""

    def encode(self, text: str) -> Mapping[str, float]:
        return Counter(text[i:i + 3] for i in range(max(1, len(text) - 2)))


def _unit(vector: Mapping[str, float]) -> dict[str, float]:
    norm = math.sqrt(sum(value * value for value in vector.values()))
    if not norm or not math.isfinite(norm):
        return {}
    return {key: value / norm for key, value in vector.items()}


class MemoryRetriever:
    def __init__(self, encoder: MemoryEncoder | None = None):
        self._encoder = encoder or CharacterEncoder()

    def rank(
        self, entries: Sequence[_Candidate], query: str, limit: int, *, include_defaults: bool,
        semantic_scores: Mapping[str, float] | None = None, usage: UsageHistory | None = None,
        now: float | None = None,
    ) -> list[_Candidate]:
        query = normalize(query)
        terms = _terms(query)
        # 有编号的查询应命中原编号，防止相邻编号只因共享前缀进入历史上下文。
        identifiers = _identifiers(terms)
        query_vector = _unit(self._encoder.encode(query))
        ranked = []
        now = time() if now is None else now
        for item in entries:
            text = normalize(f"{item.key} {item.content}")
            document_terms = _terms(text)
            default = include_defaults and item.category == "preference"
            if identifiers and identifiers.isdisjoint(document_terms):
                # 只有通用偏好能跨编号沿用。自动生成的主题摘要不属于业务编号。
                if not default or _identifiers(document_terms - {default_key(item.content)}):
                    continue
            overlap = len(terms & document_terms) / max(len(terms), 1)
            exact = query in text
            features = _unit(self._encoder.encode(text))
            similarity = sum(value * query_vector.get(key, 0) for key, value in features.items())
            # 语义召回已经独立通过阈值。取两种相似度中较高的一个，避免重复命中叠加权重。
            semantic = semantic_scores.get(item.memory_id) if semantic_scores else None
            # 重要或新近的无关事件不能单凭加权分数入围。
            relevant = exact or overlap > 0 or similarity >= 0.30 or semantic is not None
            if not (relevant or default):
                continue
            if semantic is not None:
                similarity = max(similarity, semantic)
            recency = 1 / (1 + max(0, now - item.updated_at) / _MONTH)
            score = (0.45 * max(float(exact), overlap) + 0.35 * similarity
                     + 0.12 * item.importance + 0.08 * recency)
            # 默认带入的偏好不能仅凭历史访问压过与问题相关的条目。
            if relevant and usage:
                score += _visit_bonus(usage.get((item.memory_id, item.version), ()), now)
            ranked.append((score, item.updated_at, item.memory_id, item))
        ranked.sort(key=lambda row: row[:3], reverse=True)
        return [row[-1] for row in ranked[:limit]]
