"""运行 python -m tests.memory_quality，对比合成语料上的字面与混合排序。

默认用固定概念词表产生向量，验证检索逻辑。可在脚本中显式传入 DenseEncoder 评估其他编码器。
"""

import argparse
import asyncio
import json
import math

from core.features.memory.models import MemoryEntry
from core.features.memory.policy import default_key
from core.features.memory.ports import DenseEncoder
from core.features.memory.retrieval import MemoryRetriever
from core.features.memory.semantic import SemanticMemory

_DOCUMENTS = {
    "parking": "轿车停在地下车库",
    "meeting": "项目会议在周五下午",
    "coffee": "咖啡不加糖",
    "layout": "周报采用表格",
    "cold": "样品储存在低温冷库",
    "order1": "WO-2401 缺少钢板",
    "order2": "WO-2402 库存充足",
}

# 每个正例有一个目标，负例预期空结果。词表与答案分开，编码器不接收目标编号。
_CASES = (
    ("地下车库", "parking"), ("汽车放哪儿", "parking"),
    ("项目会议", "meeting"), ("例会时间", "meeting"),
    ("咖啡", "coffee"), ("拿铁的甜度", "coffee"),
    ("周报", "layout"), ("报告排版", "layout"),
    ("低温", "cold"), ("试件如何冷藏", "cold"),
    ("WO-2401 板材", "order1"), ("WO-2402", "order2"),
    ("WO-2403 钢板", None), ("WO-2501 板材", None), ("今天气温", None), ("附近医院", None),
)


class FixtureEncoder:
    _CONCEPTS = (
        ("轿车", "汽车"), ("会议", "例会"), ("咖啡", "拿铁"), ("周报", "报告"),
        ("冷库", "冷藏"), ("钢板", "板材"), ("库存", "余量"),
    )

    async def encode(self, text: str) -> list[float]:
        return [float(any(word in text for word in group)) for group in self._CONCEPTS]


def _unit(vector: list[float]) -> list[float]:
    norm = math.hypot(*vector)
    return [v / norm for v in vector] if norm else vector


def _metrics(rows: list[tuple[str, str | None, list[str]]], k: int) -> dict:
    ranks, errors = [], []
    negatives = false_positives = 0
    for query, expected, results in rows:
        if expected is None:
            negatives += 1
            false_positives += int(bool(results))
            if not results:
                continue
        else:
            rank = results.index(expected) + 1 if expected in results else 0
            ranks.append(rank)
            if rank == 1:
                continue
        errors.append({"query": query, "expected": expected, "actual": results})
    return {
        f"Hit@{k}": round(sum(bool(r) for r in ranks) / len(ranks), 4),
        f"MRR@{k}": round(sum(1 / r for r in ranks if r) / len(ranks), 4),
        "false_positive_rate": round(false_positives / negatives, 4),
        "misses_or_not_first": errors,
    }


async def evaluate(
    encoder: DenseEncoder | None = None, *, k: int = 3, min_score: float = SemanticMemory.min_score,
) -> dict:
    """正例算命中率和截断倒数排名均值，负例算误召率。使用精确余弦，不依赖数据库。"""
    if not 1 <= k <= 20 or not 0 <= min_score <= 1:
        raise ValueError("k 或相似度阈值无效。")
    encoder = encoder if encoder is not None else FixtureEncoder()
    retriever = MemoryRetriever()
    documents = [
        MemoryEntry(
            memory_id=identifier, user_id="sample", role_id="", key=default_key(text), content=text,
            category="fact", importance=0.5, explicit=True, version=1, source_root_id="sample",
            created_at=1, updated_at=1, expires_at=None,
        )
        for identifier, text in _DOCUMENTS.items()
    ]
    vectors = {d.memory_id: _unit(await encoder.encode(d.content)) for d in documents}
    runs = {"lexical": [], "hybrid": []}
    for query, target in _CASES:
        vector = _unit(await encoder.encode(query))
        scores = {key: sum(a * b for a, b in zip(vector, values, strict=True)) for key, values in vectors.items()}
        relevant = {key: value for key, value in scores.items() if value >= min_score and value > 0}
        for strategy, features in (("lexical", {}), ("hybrid", relevant)):
            hits = retriever.rank(documents, query, k, include_defaults=False, semantic_scores=features, now=1)
            runs[strategy].append((query, target, [hit.memory_id for hit in hits]))
    return {
        "encoder": type(encoder).__name__, "min_score": min_score, "cases": len(_CASES),
        "positives": sum(target is not None for _, target in _CASES),
        **{strategy: _metrics(rows, k) for strategy, rows in runs.items()},
    }


async def main() -> dict:
    parser = argparse.ArgumentParser(description="在固定合成语料上比较字面和混合召回。")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--min-score", type=float, help="默认使用对应编码器的配置阈值")
    parser.add_argument("--live", action="store_true", help="向百炼发送合成文本进行编码，会产生费用")
    args = parser.parse_args()
    if not args.live:
        return await evaluate(k=args.k, min_score=SemanticMemory.min_score if args.min_score is None else args.min_score)

    from app.bootstrap.model import build_model
    from app.settings import MilvusSettings
    from core.adapters.embedding import DashScopeEncoder

    config = MilvusSettings.from_env() or MilvusSettings()
    model = build_model()
    try:
        encoder = DashScopeEncoder(model.client, model=config.embedding_model, dimension=config.dimension)
        threshold = config.min_score if args.min_score is None else args.min_score
        report = await evaluate(encoder, k=args.k, min_score=threshold)
        return {**report, "model": config.embedding_model, "dimension": config.dimension}
    finally:
        await model.client.close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
