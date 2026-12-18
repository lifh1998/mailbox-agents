"""项目部署配置。只在宿主启动时打开外部资源。"""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path

from agentscope.model import ChatModelBase

from config import RuntimeSettings
from core.adapters.bus.memory import InMemoryConversationBus
from core.adapters.sqlite import SQLiteStorage
from core.ports.bus import BusFactory, WakeSignal
from core.ports.storage import Storage

from .model import build_model


@dataclass(frozen=True)
class Resources:
    store: Storage
    model: ChatModelBase
    bus_factory: BusFactory
    signal: WakeSignal | None


async def _redis_bus(
    path: Path, settings: RuntimeSettings, resources: AsyncExitStack,
) -> tuple[BusFactory, WakeSignal]:
    from redis.asyncio import Redis
    from redis.exceptions import RedisError

    from core.adapters.bus.redis import RedisConversationBus, RedisWakeSignal

    client = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=3)
    resources.push_async_callback(client.aclose)
    try:
        await client.ping()
    except RedisError as exc:
        raise RuntimeError("无法连接 Redis，请检查 TEAM_REDIS_URL 和 Redis 服务。") from exc
    namespace = "agent-jobs:" + sha256(os.fsencode(os.path.normcase(path.resolve()))).hexdigest()[:24]
    return partial(RedisConversationBus, client, namespace), RedisWakeSignal(client, namespace)


@asynccontextmanager
async def open_resources(path: Path, settings: RuntimeSettings) -> AsyncIterator[Resources]:
    """按打开顺序的逆序释放。连接探测、建库和模型创建失败也会清理。"""
    async with AsyncExitStack() as resources:
        bus_factory: BusFactory = InMemoryConversationBus
        signal = None
        if settings.bus == "redis":
            bus_factory, signal = await _redis_bus(path, settings, resources)
        store = SQLiteStorage(path)
        resources.callback(store.close)
        model = build_model()
        resources.push_async_callback(model.client.close)
        yield Resources(store, model, bus_factory, signal)
