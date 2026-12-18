"""从持久任务队列唤醒角色，同一个 Agent 会话只执行一轮。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from core.domain.jobs import Job
from core.ports.bus import WakeSignal
from core.ports.storage import DispatchStore

DISPATCH_TICK_SECONDS = 2.0
logger = logging.getLogger(__name__)


class WakeDispatcher:
    def __init__(
        self,
        store: DispatchStore,
        run: Callable[[Job], Awaitable[None]],
        eligible: Callable[[Job], bool],
        retryable: Callable[[Job], bool],
        *,
        signal: WakeSignal | None = None,
        on_recovered: Callable[[Job], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._run = run
        self._eligible = eligible
        self._retryable = retryable
        self._signal = signal
        self._on_recovered = on_recovered
        self._runs: dict[str, tuple[Job, asyncio.Task]] = {}
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._heartbeat: asyncio.Task | None = None
        self._listener: asyncio.Task | None = None
        self.stopping = False

    def wake(self) -> None:
        self._wake.set()

    async def notify(self) -> None:
        self.wake()
        if self._signal is not None:
            await self._signal.publish()

    def active(self, key: str | None) -> Job | None:
        entry = self._runs.get(key)
        return entry[0] if entry and not entry[1].done() else None

    def finish(self, job: Job) -> None:
        if self.active(job.actor_session_key) == job:
            del self._runs[job.actor_session_key]
        self.wake()

    def request_stop(self) -> None:
        for running, task in list(self._runs.values()):
            current = self._store.get_job(running.job_id)
            if current and current.cancel_requested and not task.cancelling():
                task.cancel()

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        # Redis 发布阻塞时，本进程仍需要给正在执行的任务续租。
        self._heartbeat = asyncio.create_task(self._maintain_leases())
        if self._signal is not None:
            self._listener = asyncio.create_task(self._signal.listen(self.wake))
        self.wake()

    async def shutdown(self) -> None:
        self.stopping = True
        tasks = [task for _, task in self._runs.values()]
        tasks.extend(task for task in (self._task, self._heartbeat, self._listener) if task is not None)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._store.release_claims()

    async def _loop(self) -> None:
        while not self.stopping:
            try:
                async with asyncio.timeout(DISPATCH_TICK_SECONDS):
                    await self._wake.wait()
            except TimeoutError:
                pass
            if self.stopping:
                break
            self._wake.clear()
            try:
                self.request_stop()
                recovered = self._store.recover_jobs()
                self._schedule()
                if self._on_recovered is not None:
                    for job in recovered:
                        await self._on_recovered(job)
            except Exception:
                logger.exception("Could not schedule durable Agent jobs")

    async def _maintain_leases(self) -> None:
        while not self.stopping:
            await asyncio.sleep(DISPATCH_TICK_SECONDS)
            try:
                self.request_stop()
                for job, task in list(self._runs.values()):
                    current = self._store.get_job(job.job_id)
                    if not task.cancelling() and (
                        current is None or current.turn_id != job.turn_id
                        or current.attempts != job.attempts or current.status == "queued"
                        or (current.status == "running" and not self._store.renew_job(job))
                    ):
                        task.cancel()
            except Exception:
                logger.exception("Could not renew durable Agent job leases")

    def _schedule(self) -> None:
        for job in self._store.pending_jobs():
            key = job.actor_session_key
            if key is None or self.active(key):
                continue
            with self._store.transaction():
                if not self._eligible(job):
                    continue
                claimed = self._store.claim_job(job.job_id, retryable=self._retryable(job))
            if claimed is not None:
                task = asyncio.create_task(self._run(claimed))
                self._runs[key] = (claimed, task)
                task.add_done_callback(lambda task, job=claimed: self._task_done(job, task))

    def _task_done(self, job: Job, task: asyncio.Task) -> None:
        entry = self._runs.get(job.actor_session_key)
        if entry and entry[1] is task:
            del self._runs[job.actor_session_key]
            # 任务尚未进入协程时也可能收到取消。
            if task.cancelled() and not self.stopping:
                self._store.finish_job(job, "cancelled")
            elif not task.cancelled() and (error := task.exception()) is not None:
                logger.error("Agent job crashed job=%s", job.job_id, exc_info=error)
                if not self.stopping:
                    self._store.finish_job(job, "failed", detail=str(error))
        self.wake()
