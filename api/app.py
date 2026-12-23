"""FastAPI 宿主，按生命周期装配团队。"""

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI

from bootstrap.application import open_application
from core.ports.storage import StorageFactory
from config import RuntimeSettings, auth_file_from_env
from core import ApprovalPreview, MemberRegistration, TeamApp

from .auth import register_identity
from .health import register_health
from .routes import register_routes
from .static import mount_static
from .workspace import register_workspace


def create_app(
    *, settings: RuntimeSettings | None = None, storage_factory: StorageFactory | None = None,
    team: TeamApp | None = None,
    members: Sequence[MemberRegistration] = (),
    load_members: Callable[[], AbstractAsyncContextManager[Sequence[MemberRegistration]]] | None = None,
    approval_preview: ApprovalPreview | None = None,
    examples: Sequence[dict[str, str]] = (),
    single_process: bool = False,
) -> FastAPI:
    """创建 HTTP 宿主，兼容旧版按专家传参的调用。"""
    if team and (members or load_members or approval_preview or examples or single_process):
        raise ValueError("请将团队配置集中在 TeamApp 中，避免两处配置冲突。")
    profile = team or TeamApp(
        members=tuple(members), load_members=load_members, approval_preview=approval_preview,
        examples=tuple(examples), single_process=single_process,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with open_application(profile, settings=settings, storage_factory=storage_factory) as services:
            app.state.services = services
            try:
                yield
            finally:
                del app.state.services

    app = FastAPI(title="Mailbox Agents", lifespan=lifespan)
    register_identity(app, settings.auth_file if settings is not None else auth_file_from_env())
    register_health(app)
    mount_static(app)
    register_routes(app)
    register_workspace(app)
    return app


app = create_app()
