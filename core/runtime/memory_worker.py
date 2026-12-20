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

logger = logging.getLogger(__name__)
POLL_SECONDS = 1.0
# 包含模型结构化输出纠正时间，短于存储层的 120 秒租约。
EXTRACTION_TIMEOUT = 60.0


class MemoryWorker:
    def __init__(self, store: Storage, model: ChatModelBase, memory: MemoryService) -> None:
        self._queue: ExtractionQueue = memory.store
        self._extractor = MemoryExtractor(store, model, memory)
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._consume(), name="memory-extraction")

    async def shutdown(self) -> None:
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._task = None

    async def _consume(self) -> None:
        while True:
            try:
                if await self.run_once():
                    # 无需调用模型时也给前台任务和关闭请求让出执行权。
                    await asyncio.sleep(0)
                    continue
            except Exception:
                # 领取或结算故障只影响队列。禁止在日志输出模型、校验器或驱动的原始异常。
                logger.warning("记忆队列暂时不可用，稍后重试。")
            await asyncio.sleep(POLL_SECONDS)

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
