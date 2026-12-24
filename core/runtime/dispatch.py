"""从持久任务队列唤醒角色，同一个 Agent 会话只执行一轮。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic

from core.contracts.bus import WakeSignal
from core.contracts.jobs import Job
from core.contracts.work import run_storage

from .storage import DispatchStore, PagedDispatch

DISPATCH_TICK_SECONDS = 2.0
DISPATCH_BATCH_SIZE = 32
MAX_POLL_GAP = 30.0
REPORT_INTERVAL = 60.0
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
        self._settlements: set[asyncio.Task] = set()
        self._after = 0
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._heartbeat: asyncio.Task | None = None
        self._listener: asyncio.Task | None = None
        self.stopping = False
        self._last_scan = self._last_heartbeat = self._last_report = 0.0
        self._claimed = self._recovered = self._failures = 0

    @property
    def healthy(self) -> bool:
        tasks = [self._task, self._heartbeat]
        if self._signal is not None:
            tasks.append(self._listener)
        # 单看 Task.done() 发现不了卡在数据库调用中的循环。
        recent = monotonic() - min(self._last_scan, self._last_heartbeat) < MAX_POLL_GAP
        return not self.stopping and recent and all(task is not None and not task.done() for task in tasks)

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
        self.wake()

    def start(self) -> None:
        self._last_scan = self._last_heartbeat = self._last_report = monotonic()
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
        await asyncio.gather(*self._settlements, return_exceptions=True)
        await run_storage(self._store, self._store.release_claims)

    async def _loop(self) -> None:
        while not self.stopping:
            try:
                # 继续下一页时保留并发到达的唤醒。到队尾才重新检查前面未就绪的候选。
                recovered = []
                if self._after:
                    await asyncio.sleep(0)
                else:
                    try:
                        async with asyncio.timeout(DISPATCH_TICK_SECONDS):
                            await self._wake.wait()
                    except TimeoutError:
                        pass
                    self._wake.clear()
                    await self._check_runs(renew=False)
                    recovered = await run_storage(self._store, self._store.recover_jobs)
                self._recovered += len(recovered)
                await self._schedule()
                self._last_scan = monotonic()
                if self._on_recovered is not None:
                    for job in recovered:
                        await self._on_recovered(job)
            except Exception:
                self._after = 0
                self._failures += 1
                logger.exception("Could not schedule durable Agent jobs")

    async def _maintain_leases(self) -> None:
        while not self.stopping:
            await asyncio.sleep(DISPATCH_TICK_SECONDS)
            await self._check_runs(renew=True)
            self._last_heartbeat = monotonic()
            if self._last_heartbeat - self._last_report >= REPORT_INTERVAL:
                logger.info(
                    "dispatcher active=%d claimed=%d recovered=%d failures=%d scan_age=%.2fs",
                    len(self._runs), self._claimed, self._recovered, self._failures,
                    self._last_heartbeat - self._last_scan,
                )
                self._last_report = self._last_heartbeat
                self._claimed = self._recovered = self._failures = 0

    def _should_stop(self, job: Job, renew: bool) -> bool:
        current = self._store.get_job(job.job_id)
        if current is None or current.cancel_requested:
            return True
        return renew and (
            current.turn_id != job.turn_id or current.attempts != job.attempts or current.status == "queued"
            or (current.status == "running" and not self._store.renew_job(job))
        )

    async def _check_runs(self, *, renew: bool) -> None:
        async def check(job: Job, task: asyncio.Task) -> None:
            try:
                stop = await run_storage(self._store, self._should_stop, job, renew)
                if stop and not task.cancelling() and self.active(job.actor_session_key) == job:
                    task.cancel()
            except Exception as exc:
                self._failures += 1
                logger.warning("Could not check job lease (%s)", type(exc).__name__)

        await asyncio.gather(*(check(job, task) for job, task in self._runs.values()))

    def _claim(self, candidate: Job) -> Job | None:
        if isinstance(self._store, PagedDispatch):
            with self._store.try_conversation(candidate.conversation_id) as acquired:
                if not acquired:
                    return None
                current = self._store.get_job(candidate.job_id)
                if not current or current.status != "queued" or current.cancel_requested or not self._eligible(current):
                    return None
                return self._store.claim_job(current.job_id, retryable=self._retryable(current))
        with self._store.transaction():
            if self._eligible(candidate):
                return self._store.claim_job(candidate.job_id, retryable=self._retryable(candidate))
        return None

    async def _schedule(self) -> None:
        if isinstance(self._store, PagedDispatch):
            jobs, self._after = await run_storage(
                self._store, self._store.pending_page, self._after, DISPATCH_BATCH_SIZE,
            )
        else:
            jobs = await run_storage(self._store, self._store.pending_jobs)
        for job in jobs:
            key = job.actor_session_key
            if key is None or self.active(key):
                continue
            claimed = await run_storage(self._store, self._claim, job)
            if claimed is not None:
                self._claimed += 1
                task = asyncio.create_task(self._run(claimed))
                self._runs[key] = (claimed, task)
                task.add_done_callback(lambda task, job=claimed: self._task_done(job, task))

    def _task_done(self, job: Job, task: asyncio.Task) -> None:
        entry = self._runs.get(job.actor_session_key)
        if entry and entry[1] is task:
            del self._runs[job.actor_session_key]
            # 任务尚未进入协程时也可能收到取消。
            error = None if task.cancelled() else task.exception()
            if error is not None:
                logger.error("Agent job crashed job=%s", job.job_id, exc_info=error)
            if not self.stopping and (task.cancelled() or error is not None):
                pending = asyncio.create_task(self._settle(job, error))
                self._settlements.add(pending)
                pending.add_done_callback(self._settlements.discard)
                return
        self.wake()

    async def _settle(self, job: Job, error: BaseException | None) -> None:
        try:
            await run_storage(
                self._store, self._store.finish_job, job, "failed" if error else "cancelled",
                detail=str(error) if error else None,
            )
        except Exception as exc:
            logger.warning("Could not settle job (%s)", type(exc).__name__)
        finally:
            self.wake()
