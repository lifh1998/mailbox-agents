"""长期记忆装配边界。存储、模型与索引由宿主提供，工作进程随团队启停。"""

import asyncio
from dataclasses import dataclass

from agentscope.model import ChatModelBase

from core.contracts.work import run_storage

from .agents.conflicts import MemoryConflictJudge
from .models import Memory
from .ports import ExtractionSource, MemoryEncoder
from .resources import MemoryResources
from .semantic import SemanticMemory
from .service import MemoryService
from .workers.base import QueueWorker
from .workers.extraction import MemoryWorker
from .workers.indexing import MemoryIndexWorker


@dataclass(frozen=True)
class MemoryModule:
    resources: MemoryResources
    service: MemoryService | None
    workers: tuple[QueueWorker, ...]

    @classmethod
    def build(
        cls, source: ExtractionSource, model: ChatModelBase, policy: Memory | None,
        *, encoder: MemoryEncoder | None = None, semantic: SemanticMemory | None = None,
    ) -> "MemoryModule | None":
        if semantic is not None and policy is None:
            raise TypeError("语义召回需要启用长期记忆。")
        resources = MemoryResources.for_storage(source)
        if resources is None:
            if policy is not None:
                raise TypeError("启用长期记忆需要支持 memories 的存储驱动。")
            return None
        resources.configure(policy, semantic=semantic is not None)
        if policy is None:
            # 即使当前关闭记忆，也要继续按原有效期清理历史投影。
            return cls(resources, None, ())
        service = MemoryService(
            resources, policy, encoder=encoder, semantic=semantic,
            conflicts=MemoryConflictJudge(model) if policy.detect_conflicts else None,
        )
        workers: list[QueueWorker] = []
        if policy.auto_extract:
            workers.append(MemoryWorker(source, model, service))
        if semantic and resources.index_queue is not None:
            workers.append(MemoryIndexWorker(resources.index_queue, semantic))
        return cls(resources, service, tuple(workers))

    def start(self) -> None:
        for worker in self.workers:
            worker.start()

    async def cleanup(self) -> None:
        if self.resources.history is not None:
            await run_storage(self.resources.store, self.resources.history.expire)

    async def shutdown(self) -> None:
        if self.workers:
            await asyncio.gather(*(worker.shutdown() for worker in self.workers))
            self.resources.store.configure_extraction(False)
