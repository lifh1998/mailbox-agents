"""消费独立的记忆提取队列。运行与重试不占用用户会话的执行权。"""

import asyncio
import logging

from agentscope.exception import StructuredOutputError
from agentscope.model import ChatModelBase
from pydantic import ValidationError

from core.contracts.work import run_storage
from core.features.memory.agents.extractor import MemoryExtractor
from core.features.memory.ports import ExtractionQueue, ExtractionSource
from core.features.memory.service import MemoryService

from .base import QueueWorker, claim_ticket

logger = logging.getLogger(__name__)
# 包含模型结构化输出纠正时间，短于存储层的 120 秒租约。
EXTRACTION_TIMEOUT = 60.0


class MemoryWorker(QueueWorker):
    def __init__(self, store: ExtractionSource, model: ChatModelBase, memory: MemoryService) -> None:
        super().__init__("memory-extraction")
        self._queue: ExtractionQueue = memory.store
        self._extractor = MemoryExtractor(store, model, memory)

    async def run_once(self) -> bool:
        """最多领取一项工作。返回是否领到，提交时由存储复核租约及来源版本。"""
        ticket = await claim_ticket(self._queue)
        if ticket is None:
            return False
        try:
            async with asyncio.timeout(EXTRACTION_TIMEOUT):
                drafts = await self._extractor.extract(ticket.root_id)
        except asyncio.CancelledError:
            try:
                await run_storage(self._queue, self._queue.release, ticket)
            except Exception:
                logger.warning("记忆任务未能主动归还，将由租约到期恢复。")
            raise
        except TimeoutError:
            await run_storage(self._queue, self._queue.fail, ticket, "timeout")
        except (ValidationError, StructuredOutputError):
            await run_storage(self._queue, self._queue.fail, ticket, "validation")
        except Exception:
            await run_storage(self._queue, self._queue.fail, ticket, "model")
        else:
            try:
                await run_storage(self._queue, self._queue.complete, ticket, drafts)
            except Exception:
                await run_storage(self._queue, self._queue.fail, ticket, "storage")
        return True
