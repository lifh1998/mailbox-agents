"""独立消费索引待办。存储只在领取、结算或归还时持有短事务。"""

import asyncio
import logging

from core.contracts.work import run_storage
from core.features.memory.ports import MemoryIndexQueue
from core.features.memory.semantic import SemanticMemory

from .base import QueueWorker, claim_ticket

logger = logging.getLogger(__name__)


class MemoryIndexWorker(QueueWorker):
    def __init__(self, queue: MemoryIndexQueue, semantic: SemanticMemory):
        super().__init__("memory-index")
        self._queue = queue
        self._semantic = semantic
        queue.configure(semantic.target, rebuild=semantic.rebuild)

    async def run_once(self) -> bool:
        ticket = await claim_ticket(self._queue)
        if ticket is None:
            return False
        try:
            async with asyncio.timeout(30):
                await self._semantic.deliver(ticket)
            await run_storage(self._queue, self._queue.complete, ticket)
        except asyncio.CancelledError:
            try:
                await run_storage(self._queue, self._queue.release, ticket)
            except Exception:
                logger.warning("索引任务归还失败，将由租约到期恢复。")
            raise
        except Exception as exc:
            logger.warning("记忆索引同步失败，将退避重试 (%s)。", type(exc).__name__)
            await run_storage(self._queue, self._queue.fail, ticket)
        return True
