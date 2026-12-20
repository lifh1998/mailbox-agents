"""管理角色执行与调度。会话用例只需要 JobRuntime 定义的生命周期操作。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from core.agents.configuration import AgentConfiguration
from core.agents.state import JOB_METADATA
from core.domain.jobs import Job
from core.ports.bus import ConversationBus, WakeSignal
from core.ports.storage import Storage

from .dispatch import WakeDispatcher
from .memory_worker import MemoryWorker
from .runner import AgentRunner

AgentFactory = Callable[[Job, ConversationBus, Callable[[], Awaitable[None]]], AgentConfiguration]
logger = logging.getLogger(__name__)
SWEEP_INTERVAL_SECONDS = 3600


class AgentRuntime:
    def __init__(
        self, store: Storage, configure: AgentFactory, *,
        get_bus: Callable[[str], ConversationBus],
        snapshot: Callable[[str], dict],
        on_recovered: Callable[[Job], Awaitable[None]],
        retryable: Callable[[Job], bool],
        wait_for_members: bool = False,
        signal: WakeSignal | None = None,
        prepare: Callable[[Job], Awaitable[None]] | None = None,
        memory_worker: MemoryWorker | None = None,
    ):
        self._store = store
        self._memory_worker = memory_worker
        self._cleanup: asyncio.Task | None = None
        self._get_bus = get_bus
        self._factory = configure
        self.retryable = retryable
        self._wait_for_members = wait_for_members
        self._dispatch = WakeDispatcher(
            store, self.run, self._eligible, retryable, signal=signal, on_recovered=on_recovered,
        )
        self._runner = AgentRunner(store, self._dispatch, get_bus, snapshot, self.configure, prepare)

    def configure(self, job: Job) -> AgentConfiguration:
        return self._factory(job, self._get_bus(job.conversation_id), self.notify)

    async def run(self, job: Job) -> None:
        """执行调用方或调度器已经领取的任务，沿用同一租约与检查点。"""
        await self._runner.run(job)

    def _eligible(self, job: Job) -> bool:
        if job.resuming:
            return True
        state = self._store.load(job.actor_session_key)
        if state.has_awaiting_tool_calls():
            # 执行项退出前可能已保存断点。只允许原执行项恢复并登记等待状态。
            reply = state.get_reply_message()
            return bool(job.attempts and reply and reply.metadata.get(JOB_METADATA) == job.job_id)
        if not self._wait_for_members or job.kind != "inbox" or job.is_member:
            return True
        return job.reply_ready(self._store.children(job))

    def start(self) -> None:
        self._dispatch.start()
        if self._memory_worker:
            self._memory_worker.start()
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self._sweep_artifacts())

    async def _sweep_artifacts(self) -> None:
        while True:
            try:
                await self._store.artifacts.cleanup()
            except Exception as exc:
                # 清理失败不应影响队列领用或续租，避免把后端路径写到日志里。
                logger.warning("Artifact cleanup failed (%s)", type(exc).__name__)
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

    async def notify(self) -> None:
        await self._dispatch.notify()

    def request_stop(self) -> None:
        self._dispatch.request_stop()

    async def shutdown(self) -> None:
        if self._cleanup:
            self._cleanup.cancel()
            await asyncio.gather(self._cleanup, return_exceptions=True)
            self._cleanup = None
        try:
            await self._dispatch.shutdown()
        finally:
            if self._memory_worker:
                await self._memory_worker.shutdown()
                self._store.memories.configure_extraction(False)
