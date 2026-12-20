"""应用组合根。一个生命周期共享一支运行中的团队和一组应用服务。"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from config import DEFAULT_DB, RuntimeSettings
from core import TeamApp
from service import ChatService, SubscriptionService, TaskService
from service.workspace_service import WorkspaceService

from .resources import open_resources


@dataclass(frozen=True)
class Application:
    chat: ChatService
    tasks: TaskService
    subscriptions: SubscriptionService
    workspace: WorkspaceService


@asynccontextmanager
async def open_application(
    team: TeamApp, db_path: Path | None = None, settings: RuntimeSettings | None = None,
) -> AsyncIterator[Application]:
    runtime = settings or RuntimeSettings.from_env()
    if team.single_process and runtime.workers != 1:
        raise RuntimeError("当前团队依赖进程内共享状态，请使用单个 worker。")
    path = db_path or Path(os.getenv("TEAM_DB", str(DEFAULT_DB)))
    async with open_resources(path, runtime) as resources:
        async with team.open(
            resources.store, resources.model, bus_factory=resources.bus_factory, signal=resources.signal,
            workspace=team.workspace or resources.workspace,
            memory=team.memory or runtime.memory,
        ) as running:
            # 应用只接收成员的公开资料，工具、凭证和系统提示词留在团队内部。
            roster = tuple((m.role.name, m.role.load_description()) for m in running.members)
            yield Application(
                chat=ChatService(running.sessions, team.leader_name, roster, team.examples),
                tasks=TaskService(running.tasks),
                subscriptions=SubscriptionService(running.events),
                workspace=WorkspaceService(resources.store.artifacts.for_session),
            )
