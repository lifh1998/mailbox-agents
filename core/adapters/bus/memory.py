"""进程内总线使用有界事件窗口和分段回放。"""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator
from uuid import uuid4

from core.contracts.bus import HEARTBEAT_SECONDS, REPLAY_WINDOW, ConversationBus

SEGMENT_FLUSH_SECONDS = 2.0
_RESYNC = object()


class InMemoryConversationBus(ConversationBus):
    def __init__(self, session_id: str, generation: str | None = None, *, queue_size: int = 256) -> None:
        if queue_size < 1:
            raise ValueError("订阅队列容量必须为正数。")
        self.session_id = session_id
        self._queue_size = queue_size
        self.closed = False
        self.generation = generation or uuid4().hex
        self._seq = 0
        self._evicted_through = 0
        self._events: deque[dict] = deque(maxlen=REPLAY_WINDOW)
        self._subscribers: set[asyncio.Queue] = set()
        self._segment: list[str] = []
        self._segment_stamp: dict = {}
        self._timer: asyncio.TimerHandle | None = None

    async def _publish(self, event: dict) -> None:
        # 断线期间的增量只随段回放，必须先完成工具前的正文，再通知客户端清空草稿。
        if event["type"] == "activity" and event["data"].get("kind") == "tool":
            self._flush_segment()
        self._append(event)

    def _append(self, payload: dict, *, replayable: bool = True) -> None:
        if self.closed:
            return
        self._seq += 1
        event = {"seq": self._seq, "id": self._cursor(self._seq), **payload}
        if replayable:
            if len(self._events) == self._events.maxlen:
                self._evicted_through = self._events[0]["seq"]
            self._events.append(event)
        for queue in self._subscribers:
            if queue.full():
                # 任意截断文本增量会拼出错误的回答。只让落后的订阅者退回快照。
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(_RESYNC)
            else:
                queue.put_nowait(event)

    async def answer_delta(self, text: str, **stamp) -> None:
        """实时发送文本增量，回放时用合并后的 answer_segment 补齐文本。"""
        if self.closed:
            return
        if self._segment and self._segment_stamp != stamp:
            self._flush_segment()
        self._segment_stamp = stamp
        self._append(self._event("answer_delta", {"delta": text}, **stamp), replayable=False)
        self._segment.append(text)
        if self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(
                SEGMENT_FLUSH_SECONDS, self._flush_segment,
            )

    async def flush_segment(self) -> None:
        self._flush_segment()

    def _flush_segment(self) -> None:
        """把已累积的文本增量合并成一条可回放的段事件。"""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._segment:
            return
        text = "".join(self._segment)
        self._segment.clear()
        self._append(self._event("answer_segment", {"text": text}, **self._segment_stamp))

    def _cursor(self, seq: int) -> str:
        return f"{self.generation}:{seq}"

    def _resume_after(self, cursor: str) -> int | None:
        generation, _, raw_seq = cursor.partition(":")
        if generation != self.generation or len(raw_seq) > 20 or not raw_seq.isascii() or not raw_seq.isdecimal():
            return None
        seq = int(raw_seq)
        return seq if self._evicted_through <= seq <= self._seq else None

    async def close(self) -> None:
        self._flush_segment()
        self.closed = True
        for queue in self._subscribers:
            # 唤醒等待 queue.get() 的订阅者，让它及时发现总线已关闭。
            if queue.empty():
                queue.put_nowait(None)

    async def _read(self, cursor: str) -> AsyncGenerator[dict | None, None]:
        """用回放或会话快照建立基线，随后跟播。"""
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_size)
        # 先注册队列，确保回放期间的新事件也能收到。重叠部分按 seq 去重。
        self._subscribers.add(queue)
        try:
            max_seen = self._resume_after(cursor)
            if max_seen is None:
                max_seen = self._seq
                yield {"id": self._cursor(max_seen), "type": "snapshot"}
            else:
                for event in [event for event in self._events if event["seq"] > max_seen]:
                    yield event
                    max_seen = event["seq"]
            while not (self.closed and queue.empty()):
                try:
                    event = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield None
                    continue
                if event is None:
                    continue
                if event is _RESYNC:
                    # 以实际恢复消费时的位置为准，后续跳过已包含在快照中的事件。
                    max_seen = self._seq
                    yield {"id": self._cursor(max_seen), "type": "snapshot"}
                    continue
                if event["seq"] > max_seen:
                    yield event
                    max_seen = event["seq"]
        finally:
            self._subscribers.discard(queue)
