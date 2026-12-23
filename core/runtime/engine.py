"""管理角色执行与调度。会话用例只需要 JobRuntime 定义的生命周期操作。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from core.agents.configuration import AgentConfiguration
from core.agents.state import JOB_METADATA
from core.domain.jobs import Job
from core.domain.mailbox import ReplyBatch
from core.memory.resources import MemoryResources
from core.ports.bus import ConversationBus, WakeSignal
from core.ports.storage import Storage
from core.ports.work import run_storage

from .dispatch import WakeDispatcher
from .queue_worker import QueueWorker
from .runner import AgentRunner

AgentFactory = Callable[[Job, ConversationBus], AgentConfiguration]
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
        memory_workers: tuple[QueueWorker, ...] = (),
    ):
        self._store = store
        self._memory_workers = memory_workers
        self._memories = MemoryResources.for_storage(store)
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
        return self._factory(job, self._get_bus(job.conversation_id))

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
        # 已绑定的信件按原检查点重试，不会重新领取或合并这封来信。
        if not self._wait_for_members or job.kind != "inbox" or job.is_member or job.input_bound:
            return True
        family = self._store.children(job)
        if not job.reply_ready(family):
            return False
        root = self._store.get_job(job.root_job_id)
        if root is None:
            return False
        # Plan 每次接收一封信并推进对应步骤。
        if root.payload.get("mode") == "plan":
            return True
        batch = ReplyBatch.for_react(job, family)
        if batch.waiting:
            self._store.record_trace(
                job, "mail_wait", "已收到查询结果，等待其他分工完成后合并处理。",
                key=f"mail-wait:{job.job_id}", status="waiting",
            )
        return job.inbox_seq in batch.sequences

    @property
    def healthy(self) -> bool:
        return self._dispatch.healthy

    def start(self) -> None:
        self._dispatch.start()
        for worker in self._memory_workers:
            worker.start()
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self._sweep_expired())

    async def _sweep_expired(self) -> None:
        while True:
            try:
                await self._store.artifacts.cleanup()
            except Exception as exc:
                # 清理失败不应影响队列领用或续租，避免把后端路径写到日志里。
                logger.warning("Artifact cleanup failed (%s)", type(exc).__name__)
            history = self._memories.history if self._memories else None
            if history is not None:
                try:
                    await run_storage(self._store, history.expire)
                except Exception as exc:
                    logger.warning("历史片段清理失败 (%s)", type(exc).__name__)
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
            if self._memory_workers:
                await asyncio.gather(*(worker.shutdown() for worker in self._memory_workers))
                self._store.memories.configure_extraction(False)
