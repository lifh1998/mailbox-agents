"""会话事件发布、重放和最新快照对账。"""

from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing

from core.domain.jobs import Job
from core.ports.bus import BusFactory, ConversationBus


class SessionEvents:
    def __init__(
        self, entry_name: str, snapshot: Callable[[str], dict],
        bus_factory: BusFactory,
    ):
        self._entry_name = entry_name
        self._snapshot = snapshot
        self._bus_factory = bus_factory
        self._buses: dict[str, ConversationBus] = {}

    def get_bus(self, conversation: str) -> ConversationBus:
        if conversation not in self._buses:
            self._buses[conversation] = self._bus_factory(conversation)
        return self._buses[conversation]

    async def publish(self, job: Job) -> None:
        await self.get_bus(job.conversation_id).emit(
            "jobs_changed", self._snapshot(job.conversation_id), turn_id=job.turn_id,
            agent=self._entry_name, job_id=job.job_id, root_job_id=job.root_job_id,
        )

    async def subscribe(self, conversation: str, cursor: str = "") -> AsyncIterator[dict]:
        source = self.get_bus(conversation).listen(cursor, lambda: self._snapshot(conversation))
        async with aclosing(source) as events:
            async for event in events:
                if current := self._reconcile(conversation, event):
                    yield current

    def _reconcile(self, conversation: str, event: dict) -> dict | None:
        # 跨进程通知可能晚于事务提交。过期卡片必须丢弃，其余事件保留原游标。
        kind = event["type"]
        if kind not in {"done", "jobs_changed", "turn_start", "approval", "clarification"}:
            return event
        view = self._snapshot(conversation)
        data = event["data"]
        if kind == "turn_start":
            update = {"view": view}
        elif kind in {"approval", "clarification"}:
            update = view["pending" if kind == "approval" else "clarification"]
            keys = ("reply_id", "tool_call_id")
            if not update or any(update[key] != data.get(key) for key in keys):
                return None
        else:
            update = view
        return {**event, "data": {**data, **update}}

    async def close(self) -> None:
        async with AsyncExitStack() as resources:
            for bus in self._buses.values():
                resources.push_async_callback(bus.close)
            self._buses.clear()
