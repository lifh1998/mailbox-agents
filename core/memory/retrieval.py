"""先取授权候选，再做关键词与本地向量检索。检索器不保留跨请求的正文缓存。"""

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from time import time

from core.domain.memory import MemoryEntry, normalize
from core.ports.memory import MemoryEncoder

_WORDS = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+")


def _terms(text: str) -> set[str]:
    words = set()
    for word in _WORDS.findall(text):
        if word.isascii() or len(word) <= 2:
            words.add(word)
        else:
            words.update(word[i:i + 2] for i in range(len(word) - 1))
    return words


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
        self, entries: Sequence[MemoryEntry], query: str, limit: int, *, include_defaults: bool,
    ) -> list[MemoryEntry]:
        query = normalize(query)
        terms = _terms(query)
        # 有编号的查询应命中原编号，防止相邻编号只因共享前缀进入历史上下文。
        identifiers = {word for word in terms if any(c.isdigit() for c in word) and any(c.isalpha() for c in word)}
        query_vector = _unit(self._encoder.encode(query))
        ranked = []
        now = time()
        for item in entries:
            text = normalize(f"{item.key} {item.content}")
            document_terms = _terms(text)
            default = include_defaults and item.category == "preference"
            if identifiers and not identifiers.intersection(document_terms) and not default:
                continue
            overlap = len(terms & document_terms) / max(len(terms), 1)
            exact = query in text
            features = _unit(self._encoder.encode(text))
            similarity = sum(value * query_vector.get(key, 0) for key, value in features.items())
            # 重要或新近的无关事件不能单凭加权分数入围。
            if not (exact or overlap or similarity >= 0.30 or default):
                continue
            recency = 1 / (1 + max(0, now - item.updated_at) / (30 * 86400))
            score = (0.45 * max(float(exact), overlap) + 0.35 * similarity
                     + 0.12 * item.importance + 0.08 * recency)
            ranked.append((score, item.updated_at, item.memory_id, item))
        ranked.sort(key=lambda row: row[:3], reverse=True)
        return [row[-1] for row in ranked[:limit]]
