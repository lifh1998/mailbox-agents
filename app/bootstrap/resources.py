"""项目部署配置。只在宿主启动时打开外部资源。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path

from agentscope.model import ChatModelBase, DashScopeChatModel

from app.settings import RuntimeSettings, SandboxSettings
from core import Workspace
from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.bus.memory import InMemoryConversationBus
from core.adapters.sandbox import WasiSandbox
from core.contracts.bus import BusFactory, WakeSignal
from core.features.memory.semantic import SemanticMemory
from core.runtime.storage import Storage, StorageFactory

from .model import build_model


@dataclass(frozen=True)
class Resources:
    store: Storage
    model: ChatModelBase
    bus_factory: BusFactory
    signal: WakeSignal | None
    workspace: Workspace
    semantic: SemanticMemory | None = None
    bus_ping: Callable[[], Awaitable[bool]] | None = None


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


def _database_id(settings: RuntimeSettings) -> str:
    """Redis 与文件目录按稳定部署标识和团队隔离，凭证不参与公开命名。"""
    if settings.namespace:
        source = settings.namespace
    else:
        from psycopg.conninfo import conninfo_to_dict

        params = conninfo_to_dict(settings.database_url)
        source = repr(tuple(params.get(key) for key in ("host", "port", "dbname")))
    return sha256(f"{source}/{settings.database_schema}".encode()).hexdigest()[:24]


def _semantic_memory(
    settings: RuntimeSettings, model: DashScopeChatModel, resources: AsyncExitStack,
) -> SemanticMemory | None:
    config = settings.milvus
    if config is None:
        return None
    from core.adapters.embedding import DashScopeEncoder
    from core.adapters.milvus import MilvusMemoryIndex

    if find_spec("pymilvus") is None or (config.local and find_spec("milvus_lite") is None):
        raise RuntimeError("请安装 requirements-milvus.txt 并重新启动。")
    if config.local:
        Path(config.uri).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 独立集合隔离数据库和向量空间。在同一数据库更改向量库位置也要重新投递。
    encoder = DashScopeEncoder(model.client, model=config.embedding_model, dimension=config.dimension)
    space = f"v1/{_database_id(settings)}/{config.embedding_model}/{config.dimension}"
    collection = "memory_" + sha256(space.encode()).hexdigest()[:32]
    target = sha256(f"{config.uri}/{collection}".encode()).hexdigest()
    index = MilvusMemoryIndex(config.uri, collection, config.dimension, token=config.token)
    resources.push_async_callback(index.aclose)
    return SemanticMemory(
        target, encoder, index, min_score=config.min_score, timeout=config.timeout, rebuild=config.rebuild,
    )


def _storage(runtime: RuntimeSettings) -> Storage:
    """默认驱动仅在未注入工厂时加载。"""
    from core.adapters.postgres import PostgreSQLStorage

    if not runtime.database_url:
        raise ValueError("请设置 TEAM_DATABASE_URL 或传入 storage_factory。")
    settings = runtime.artifacts
    backend = None
    if settings.directory:
        backend = LocalArtifactBackend(settings.directory / f"{_database_id(runtime)}.artifacts")
    return PostgreSQLStorage(
        runtime.database_url, schema=runtime.database_schema, artifact_backend=backend,
        artifact_ttl=settings.ttl_seconds, artifact_max_bytes=settings.max_bytes,
        artifact_inline_bytes=settings.inline_bytes, artifact_read_limit=settings.read_limit,
        artifact_quota=settings.quota,
    )


async def _redis_bus(
    settings: RuntimeSettings, resources: AsyncExitStack,
) -> tuple[BusFactory, WakeSignal, Callable[[], Awaitable[bool]]]:
    from redis.asyncio import Redis
    from redis.exceptions import RedisError

    from core.adapters.bus.redis import RedisConversationBus, RedisWakeSignal

    client = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=3)
    resources.push_async_callback(client.aclose)
    try:
        await client.ping()
    except RedisError as exc:
        raise RuntimeError("无法连接 Redis，请检查 TEAM_REDIS_URL 和 Redis 服务。") from exc
    namespace = "agent-jobs:" + _database_id(settings)
    return partial(RedisConversationBus, client, namespace), RedisWakeSignal(client, namespace), client.ping


@asynccontextmanager
async def open_resources(
    settings: RuntimeSettings, *, storage_factory: StorageFactory | None = None,
) -> AsyncIterator[Resources]:
    """按打开顺序的逆序释放。连接探测、建库和模型创建失败也会清理。"""
    async with AsyncExitStack() as resources:
        bus_factory: BusFactory = InMemoryConversationBus
        signal = None
        bus_ping = None
        if settings.bus == "redis":
            bus_factory, signal, bus_ping = await _redis_bus(settings, resources)
        store = storage_factory() if storage_factory is not None else _storage(settings)
        resources.callback(store.close)
        model = build_model()
        resources.push_async_callback(model.client.close)
        semantic = _semantic_memory(settings, model, resources)
        yield Resources(store, model, bus_factory, signal, _workspace(settings.sandbox), semantic, bus_ping)
