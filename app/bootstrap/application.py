"""管理团队和外部资源的生命周期，向调用方提供应用服务。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.service import ChatService, Services, SubscriptionService, TaskService, WorkspaceService
from app.settings import RuntimeSettings
from core import TeamApp
from core.runtime.storage import StorageFactory

from .resources import open_resources


@asynccontextmanager
async def open_application(
    team: TeamApp, *, settings: RuntimeSettings, storage_factory: StorageFactory | None = None,
) -> AsyncIterator[Services]:
    if team.single_process and settings.workers != 1:
        raise RuntimeError("当前团队依赖进程内共享状态，请使用单个 worker。")
    async with open_resources(settings, storage_factory=storage_factory) as resources:
        async with team.open(
            resources.store, resources.model, bus_factory=resources.bus_factory, signal=resources.signal,
            workspace=team.workspace or resources.workspace,
            memory=team.memory or settings.memory, semantic=resources.semantic,
        ) as running:
            # 应用只接收成员的公开资料，工具、凭证和系统提示词留在团队内部。
            roster = tuple((m.role.name, m.role.load_description()) for m in running.members)

            async def ready() -> bool:
                if not running.sessions.runtime.healthy:
                    return False
                probe = getattr(resources.store, "healthcheck", None)
                # 探测只读且独立，外部超时无需像写事务一样等后台线程完成。
                if probe is not None and not await asyncio.to_thread(probe):
                    return False
                return resources.bus_ping is None or bool(await resources.bus_ping())

            yield Services(
                ready=ready,
                chat=ChatService(running.sessions, team.leader_name, roster, team.examples),
                tasks=TaskService(running.tasks),
                subscriptions=SubscriptionService(running.events),
                workspace=WorkspaceService(resources.store.artifacts.for_session),
            )
