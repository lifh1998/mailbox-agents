"""消费独立的记忆提取队列。运行与重试不占用用户会话的执行权。"""

import asyncio
import logging

from agentscope.exception import StructuredOutputError
from agentscope.model import ChatModelBase
from pydantic import ValidationError

from core.agents.memory_extractor import MemoryExtractor
from core.memory import MemoryService
from core.ports.memory import ExtractionQueue
from core.ports.storage import Storage

from .queue_worker import QueueWorker

logger = logging.getLogger(__name__)
# 包含模型结构化输出纠正时间，短于存储层的 120 秒租约。
EXTRACTION_TIMEOUT = 60.0


class MemoryWorker(QueueWorker):
    def __init__(self, store: Storage, model: ChatModelBase, memory: MemoryService) -> None:
        super().__init__("memory-extraction")
        self._queue: ExtractionQueue = memory.store
        self._extractor = MemoryExtractor(store, model, memory)

    async def run_once(self) -> bool:
        """最多领取一项工作。返回是否领到，提交时由存储复核租约及来源版本。"""
        ticket = self._queue.claim()
        if ticket is None:
            return False
        try:
            async with asyncio.timeout(EXTRACTION_TIMEOUT):
                drafts = await self._extractor.extract(ticket.root_id)
        except asyncio.CancelledError:
            try:
                self._queue.release(ticket)
            except Exception:
                logger.warning("记忆任务未能主动归还，将由租约到期恢复。")
            raise
        except TimeoutError:
            self._queue.fail(ticket, "timeout")
        except (ValidationError, StructuredOutputError):
            self._queue.fail(ticket, "validation")
        except Exception:
            self._queue.fail(ticket, "model")
        else:
            try:
                self._queue.complete(ticket, drafts)
            except Exception:
                self._queue.fail(ticket, "storage")
        return True
