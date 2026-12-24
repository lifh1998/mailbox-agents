"""将 HTTP 路由与团队生命周期装配为一个 FastAPI 应用。"""

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI

from core import ApprovalPreview, MemberRegistration, TeamApp
from core.runtime.storage import StorageFactory

from .api.auth import register_identity
from .api.health import register_health
from .api.routes import register_routes
from .api.static import mount_static
from .api.workspace import register_workspace
from .bootstrap.application import open_application
from .settings import ROOT, RuntimeSettings


def create_app(
    *, settings: RuntimeSettings | None = None, storage_factory: StorageFactory | None = None,
    team: TeamApp | None = None,
    members: Sequence[MemberRegistration] = (),
    load_members: Callable[[], AbstractAsyncContextManager[Sequence[MemberRegistration]]] | None = None,
    approval_preview: ApprovalPreview | None = None,
    examples: Sequence[dict[str, str]] = (),
    single_process: bool = False,
) -> FastAPI:
    """未指定团队或专家时仅启用内置 Leader。外部资源在应用启动时打开。"""
    if team and (members or load_members or approval_preview or examples or single_process):
        raise ValueError("请将团队配置集中在 TeamApp 中，避免两处配置冲突。")
    profile = team or TeamApp(
        members=tuple(members), load_members=load_members, approval_preview=approval_preview,
        examples=tuple(examples), single_process=single_process,
    )
    runtime = settings or RuntimeSettings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with open_application(profile, settings=runtime, storage_factory=storage_factory) as services:
            app.state.services = services
            try:
                yield
            finally:
                del app.state.services

    app = FastAPI(title="Mailbox Agents", lifespan=lifespan)
    register_identity(app, runtime.auth_file)
    register_health(app)
    mount_static(app, ROOT / "web")
    register_routes(app)
    register_workspace(app)
    return app
