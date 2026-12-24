"""后台队列共用启动、空闲等待、异常隔离和取消协议。"""

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Protocol, TypeVar

from core.contracts.work import run_storage

logger = logging.getLogger(__name__)
POLL_SECONDS = 1.0
T = TypeVar("T")


class LeaseQueue(Protocol[T]):
    def claim(self) -> T | None: ...
    def release(self, ticket: T) -> None: ...


async def claim_ticket(queue: LeaseQueue[T]) -> T | None:
    """取消可能恰好落在领取提交后，必须取回令牌才能归还租约。"""
    pending = asyncio.create_task(run_storage(queue, queue.claim))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        try:
            ticket = await pending
            if ticket is not None:
                await run_storage(queue, queue.release, ticket)
        except Exception:
            logger.warning("停机期间队列不可用，未归还的任务将由租约到期恢复。")
        raise


class QueueWorker(ABC):
    def __init__(self, name: str):
        self._name = name
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._consume(), name=self._name)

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
                    # 连续领取时也给前台任务和关闭请求让出执行权。
                    await asyncio.sleep(0)
                    continue
            except Exception:
                # 领取或结算故障只影响队列。禁止在日志输出模型、校验器或驱动的原始异常。
                logger.warning("后台队列 %s 暂时不可用，稍后重试。", self._name)
            await asyncio.sleep(POLL_SECONDS)

    @abstractmethod
    async def run_once(self) -> bool:
        """领取并处理至多一个任务，空队列返回 False。"""
