"""会话事件发布、重放和最新快照对账。"""

from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing
from weakref import WeakValueDictionary

from core.contracts.bus import BusFactory, ConversationBus
from core.contracts.jobs import Job
from core.contracts.work import run_storage


class SessionEvents:
    def __init__(
        self, entry_name: str, snapshot: Callable[[str], dict],
        bus_factory: BusFactory, *, cache_size: int = 64,
        progress: Callable[[str], dict] | None = None, store: object | None = None,
    ):
        if cache_size < 1:
            raise ValueError("总线缓存容量必须为正数。")
        self._entry_name = entry_name
        self._snapshot = snapshot
        self._progress = progress or snapshot
        self._store = store
        self._bus_factory = bus_factory
        self._cache_size = cache_size
        self._recent: OrderedDict[str, ConversationBus] = OrderedDict()
        # 回放窗口只为近期会话保活。执行器或订阅者持有的总线即使离开缓存仍可找到。
        self._buses: WeakValueDictionary[str, ConversationBus] = WeakValueDictionary()

    def get_bus(self, conversation: str) -> ConversationBus:
        bus = self._buses.get(conversation)
        if bus is None:
            bus = self._bus_factory(conversation)
            self._buses[conversation] = bus
        self._recent[conversation] = bus
        self._recent.move_to_end(conversation)
        if len(self._recent) > self._cache_size:
            self._recent.popitem(last=False)
        return bus

    async def publish(self, job: Job) -> None:
        await self.get_bus(job.conversation_id).emit(
            "jobs_changed", await run_storage(self._store, self._progress, job.conversation_id), turn_id=job.turn_id,
            agent=self._entry_name, job_id=job.job_id, root_job_id=job.root_job_id,
        )

    async def subscribe(self, conversation: str, cursor: str = "") -> AsyncIterator[dict]:
        source = self.get_bus(conversation).listen(
            cursor, lambda: run_storage(self._store, self._snapshot, conversation),
            progress=(lambda: run_storage(self._store, self._progress, conversation))
            if self._progress is not self._snapshot else None,
        )
        async with aclosing(source) as events:
            async for event in events:
                if event["type"] not in {"done", "jobs_changed", "turn_start", "approval", "clarification"}:
                    yield event
                elif current := await run_storage(self._store, self._reconcile, conversation, event):
                    yield current

    def _reconcile(self, conversation: str, event: dict) -> dict | None:
        # 跨进程通知可能晚于事务提交。过期卡片必须丢弃，其余事件保留原游标。
        kind = event["type"]
        view = self._progress(conversation)
        data = event["data"]
        if kind == "turn_start":
            update = {"view": view}
        elif kind in {"approval", "clarification"}:
            update = view["pending" if kind == "approval" else "clarification"]
            keys = ("reply_id", "tool_call_id")
            if not update or any(update[key] != data.get(key) for key in keys):
                return None
        else:
            # 终态仅在交付订阅者时补齐首屏，Redis 和内存回放窗口都不存正文副本。
            update = self._snapshot(conversation) if not view.get("busy") and self._progress is not self._snapshot else view
            # 滚动升级时，旧实例发布的完整历史也必须遵守新窗口。
            data = {k: v for k, v in data.items() if k not in {"messages", "next_before", "message_jobs"}}
        return {**event, "data": {**data, **update}}

    async def close(self) -> None:
        async with AsyncExitStack() as resources:
            for bus in tuple(self._buses.values()):
                resources.push_async_callback(bus.close)
            self._recent.clear()
            self._buses.clear()
