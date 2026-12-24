"""团队定义可复用。运行句柄及其生命周期独立于 HTTP 和部署配置。"""

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from agentscope.model import ChatModelBase

from core.contracts.bus import BusFactory, WakeSignal
from core.features.assistance.models import CommunicationPolicy
from core.features.memory.models import Memory
from core.features.memory.module import MemoryModule
from core.features.memory.ports import MemoryEncoder
from core.features.memory.semantic import SemanticMemory
from core.features.session.interaction import InteractionManager
from core.features.session.manager import SessionManager
from core.features.session.subscriptions import SessionEvents
from core.features.session.tasks import TaskManager
from core.features.workspace.service import Workspace
from core.runtime.snapshots import ApprovalPreview
from core.runtime.storage import Storage

from .assembly import AgentScopeSessionManager
from .execution import TeamExecution
from .member import MemberRegistration


@dataclass(frozen=True)
class RunningTeam:
    sessions: SessionManager
    members: tuple[MemberRegistration, ...]

    @property
    def interactions(self) -> InteractionManager:
        return self.sessions.interactions

    @property
    def tasks(self) -> TaskManager:
        return self.sessions.tasks

    @property
    def events(self) -> SessionEvents:
        return self.sessions.subscriptions

    @property
    def service(self) -> SessionManager:
        """兼容以前通过 running.service 读写会话的脚本。"""
        return self.sessions


@dataclass(frozen=True)
class TeamApp:
    """业务装配入口。定义可复用，每次 open 单独管理专家资源和调度器。"""

    members: tuple[MemberRegistration, ...] = ()
    load_members: Callable[[], AbstractAsyncContextManager[Sequence[MemberRegistration]]] | None = None
    leader_name: str = "Leader"
    approval_preview: ApprovalPreview | None = None
    examples: tuple[dict[str, str], ...] = ()
    single_process: bool = False
    workspace: Workspace | None = None
    memory: Memory | None = None
    memory_encoder: MemoryEncoder | None = None
    communication: CommunicationPolicy = CommunicationPolicy()

    @asynccontextmanager
    async def open(
        self, store: Storage, model: ChatModelBase, *,
        bus_factory: BusFactory | None = None,
        signal: WakeSignal | None = None,
        workspace: Workspace | None = None,
        memory: Memory | None = None,
        semantic: SemanticMemory | None = None,
    ) -> AsyncIterator[RunningTeam]:
        """先停止调度器再关闭专家工具，外部注入的模型和存储仍由调用方管理。"""
        async with AsyncExitStack() as resources:
            members = tuple(self.members)
            if self.load_members:
                members += tuple(await resources.enter_async_context(self.load_members()))
            sessions = create_team_service(
                store, model, members=members, leader_name=self.leader_name, approval_preview=self.approval_preview,
                bus_factory=bus_factory, signal=signal, workspace=workspace or self.workspace,
                memory=memory or self.memory, memory_encoder=self.memory_encoder, semantic=semantic,
                communication=self.communication,
            )
            resources.push_async_callback(sessions.shutdown)
            sessions.start()
            yield RunningTeam(sessions, members)


def create_team_service(
    store: Storage,
    model: ChatModelBase,
    *,
    members: Sequence[MemberRegistration] = (),
    leader_name: str = "Leader",
    bus_factory: BusFactory | None = None,
    signal: WakeSignal | None = None,
    approval_preview: ApprovalPreview | None = None,
    workspace: Workspace | None = None,
    memory: Memory | None = None,
    memory_encoder: MemoryEncoder | None = None,
    semantic: SemanticMemory | None = None,
    communication: CommunicationPolicy = CommunicationPolicy(),
) -> AgentScopeSessionManager:
    """手动管理生命周期的脚本可直接创建会话管理器。"""
    communication.validate_roles(m.role.role_id for m in members)
    module = MemoryModule.build(store, model, memory, encoder=memory_encoder, semantic=semantic)
    execution = TeamExecution(
        store, model, members, leader_name, workspace,
        memory=module.service if module else None, communication=communication,
    )
    return AgentScopeSessionManager(
        store, execution.configure, entry_name=leader_name, retryable=execution.retryable,
        bus_factory=bus_factory, signal=signal, approval_preview=approval_preview,
        wait_for_members=True, prepare=execution.prepare, background=(module,) if module else (),
    )
