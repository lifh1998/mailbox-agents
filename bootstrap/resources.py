"""项目部署配置。只在宿主启动时打开外部资源。"""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path

from agentscope.model import ChatModelBase

from config import ArtifactSettings, RuntimeSettings, SandboxSettings
from core import Workspace
from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.bus.memory import InMemoryConversationBus
from core.adapters.sandbox import WasiSandbox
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
    workspace: Workspace


def _workspace(settings: SandboxSettings) -> Workspace:
    if settings.backend == "off":
        return Workspace()
    if not WasiSandbox.available():
        if settings.backend == "wasi":
            raise RuntimeError("未找到匹配的 Python 沙箱。请安装 requirements-sandbox.txt。")
        return Workspace()
    sandbox = WasiSandbox(
        timeout_seconds=settings.timeout_seconds, memory_bytes=settings.memory_bytes,
        input_bytes=settings.input_bytes, output_bytes=settings.output_bytes, max_concurrency=settings.concurrency,
        queue_limit=settings.queue_limit, queue_timeout=settings.queue_timeout,
    )
    return Workspace(sandbox=sandbox, python_roles=settings.roles, input_bytes=settings.input_bytes)


def _database_id(path: Path) -> str:
    return sha256(os.fsencode(os.path.normcase(path.resolve()))).hexdigest()[:24]


def _storage(path: Path, settings: ArtifactSettings) -> SQLiteStorage:
    backend = None
    if settings.directory:
        # 共用父目录时按数据库隔离，清理程序只扫描当前库拥有的目录。
        backend = LocalArtifactBackend(settings.directory / f"{_database_id(path)}.artifacts")
    return SQLiteStorage(
        path, artifact_backend=backend, artifact_ttl=settings.ttl_seconds, artifact_max_bytes=settings.max_bytes,
        artifact_inline_bytes=settings.inline_bytes, artifact_read_limit=settings.read_limit, artifact_quota=settings.quota,
    )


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
    namespace = "agent-jobs:" + _database_id(path)
    return partial(RedisConversationBus, client, namespace), RedisWakeSignal(client, namespace)


@asynccontextmanager
async def open_resources(path: Path, settings: RuntimeSettings) -> AsyncIterator[Resources]:
    """按打开顺序的逆序释放。连接探测、建库和模型创建失败也会清理。"""
    async with AsyncExitStack() as resources:
        bus_factory: BusFactory = InMemoryConversationBus
        signal = None
        if settings.bus == "redis":
            bus_factory, signal = await _redis_bus(path, settings, resources)
        store = _storage(path, settings.artifacts)
        resources.callback(store.close)
        model = build_model()
        resources.push_async_callback(model.client.close)
        yield Resources(store, model, bus_factory, signal, _workspace(settings.sandbox))
