"""后台队列共用启动、空闲等待、异常隔离和取消协议。"""

import asyncio
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)
POLL_SECONDS = 1.0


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
