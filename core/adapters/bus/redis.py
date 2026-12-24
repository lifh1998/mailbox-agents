"""通过 Redis 在进程之间传递会话事件和调度信号。"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, Callable

from redis.asyncio import Redis
from redis.exceptions import RedisError

from core.contracts.bus import HEARTBEAT_SECONDS, REPLAY_WINDOW, ConversationBus

logger = logging.getLogger(__name__)
CURSOR = re.compile(r"redis:([0-9]{1,19}-[0-9]{1,19})")
STREAM_TTL_SECONDS = 3600


class RedisConversationBus(ConversationBus):
    reconcile_on_idle = True

    def __init__(self, client: Redis, namespace: str, conversation: str) -> None:
        self._client = client
        self._key = f"{namespace}:events:{conversation}"

    async def _publish(self, event: dict) -> None:
        payload = json.dumps(event, ensure_ascii=False)
        try:
            async with asyncio.timeout(2), self._client.pipeline() as pipe:
                pipe.xadd(self._key, {"event": payload}, maxlen=REPLAY_WINDOW, approximate=False)
                pipe.expire(self._key, STREAM_TTL_SECONDS)
                await pipe.execute()
        except (RedisError, TimeoutError):
            logger.warning("Could not publish conversation event %s", event["type"], exc_info=True)

    async def _read(self, cursor: str) -> AsyncGenerator[dict | None, None]:
        match = CURSOR.fullmatch(cursor)
        last = match[1] if match else None
        replay = last is not None and bool(await self._client.xrange(self._key, last, last, count=1))
        if not replay:
            tail = await self._client.xrevrange(self._key, count=1)
            last = tail[0][0] if tail else "0-0"
            yield {"id": f"redis:{last}", "type": "snapshot"}
        while True:
            # 有效游标先读完已发布的事件，首次读空立即对账。之后再阻塞跟播。
            timeout = None if replay else HEARTBEAT_SECONDS * 1000
            streams = await self._client.xread({self._key: last}, count=100, block=timeout)
            if not streams:
                replay = False
                yield None
            for _, entries in streams:
                for last, fields in entries:
                    yield {"id": f"redis:{last}", **json.loads(fields["event"])}


class RedisWakeSignal:
    def __init__(self, client: Redis, namespace: str) -> None:
        self._client = client
        self._channel = f"{namespace}:wake"

    async def publish(self) -> None:
        try:
            async with asyncio.timeout(2):
                await self._client.publish(self._channel, "wake")
        except (RedisError, TimeoutError):
            logger.warning("Could not send a dispatcher wake signal", exc_info=True)

    async def listen(self, wake: Callable[[], None]) -> None:
        while True:
            try:
                async with self._client.pubsub() as subscription:
                    await subscription.subscribe(self._channel)
                    async for event in subscription.listen():
                        if event["type"] == "message":
                            wake()
            except RedisError:
                logger.warning("Dispatcher wake subscription disconnected", exc_info=True)
                await asyncio.sleep(2)
