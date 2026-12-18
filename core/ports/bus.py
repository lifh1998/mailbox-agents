"""会话事件发布、订阅与唤醒协议。具体存储与游标算法由总线驱动实现。"""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from typing import Protocol

HEARTBEAT_SECONDS = 15
REPLAY_WINDOW = 1000


class EventPublisher(Protocol):
    async def emit(self, event_type: str, data: dict, **stamp) -> None: ...


class WakeSignal(Protocol):
    async def publish(self) -> None: ...
    async def listen(self, wake: Callable[[], None]) -> None: ...


def event_payload(data: dict, *, turn_id=None, agent=None, job_id=None, root_job_id=None) -> dict:
    payload = dict(data)
    if turn_id is not None:
        payload.setdefault("turn_id", turn_id)
        payload["event_turn_id"] = turn_id
    if agent is not None:
        payload.setdefault("agent", agent)
    if job_id is not None:
        payload.update(job_id=job_id, root_job_id=root_job_id)
    return payload


class ConversationBus(ABC):
    """模板方法统一事件格式及订阅清理。驱动只处理事件的传输、保留和游标。"""

    @staticmethod
    def _event(event_type: str, data: dict, **stamp) -> dict:
        return {"type": event_type, "data": event_payload(data, **stamp)}

    async def emit(self, event_type: str, data: dict, **stamp) -> None:
        await self._publish(self._event(event_type, data, **stamp))

    @abstractmethod
    async def _publish(self, event: dict) -> None:
        """投递已封装的事件。"""

    @abstractmethod
    def _read(self, cursor: str) -> AsyncGenerator[dict | None, None]:
        """按游标回放与跟播。空值表示心跳，游标失效时返回带新游标的 snapshot 帧。"""

    async def listen(self, cursor: str, snapshot: Callable[[], dict]) -> AsyncGenerator[dict, None]:
        async with aclosing(self._read(cursor)) as source:
            async for frame in source:
                if frame is None:
                    yield {"type": "ping"}
                elif frame["type"] == "snapshot":
                    yield {**frame, "data": snapshot()}
                else:
                    yield frame

    async def answer_delta(self, text: str, **stamp) -> None:
        await self.emit("answer_delta", {"delta": text}, **stamp)

    async def flush_segment(self) -> None:
        pass

    async def close(self) -> None:
        pass


BusFactory = Callable[[str], ConversationBus]
