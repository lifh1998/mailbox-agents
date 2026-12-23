"""团队定义可复用。运行句柄及其生命周期独立于 HTTP 和部署配置。"""

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from agentscope.model import ChatModelBase

from core.agents.memory_conflicts import MemoryConflictJudge
from core.agents.snapshots import ApprovalPreview
from core.agents.workspace import Workspace
from core.domain.assistance import CommunicationPolicy
from core.domain.memory import Memory
from core.memory import MemoryService
from core.memory.semantic import SemanticMemory
from core.ports.bus import BusFactory, WakeSignal
from core.ports.memory import MemoryEncoder
from core.ports.memory_conflicts import ConflictScope
from core.ports.storage import Storage
from core.runtime.assembly import AgentScopeSessionManager
from core.runtime.memory_index import MemoryIndexWorker
from core.runtime.memory_worker import MemoryWorker
from core.runtime.queue_worker import QueueWorker
from core.session import SessionManager
from core.session.events import SessionEvents
from core.session.interaction import InteractionManager
from core.session.tasks import TaskManager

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
    memories = getattr(store, "memories", None)
    if memory is not None and memories is None:
        raise TypeError("启用长期记忆需要支持 memories 的存储驱动。")
    index_queue = getattr(memories, "index_queue", None)
    if semantic is not None and (memory is None or index_queue is None):
        raise TypeError("语义召回需要启用长期记忆，并使用支持 index_queue 的存储。")
    history = getattr(memories, "history", None)
    if memory and memory.detect_conflicts and not isinstance(memories, ConflictScope):
        raise TypeError("冲突判别需要存储提供 scope_stamp，旧驱动可设置 detect_conflicts=False。")
    if memory and memory.history and history is None:
        raise TypeError("历史检索需要支持 history 的记忆存储驱动。")
    service = MemoryService(
        memories, memory, encoder=memory_encoder, semantic=semantic,
        conflicts=MemoryConflictJudge(model) if memory.detect_conflicts else None,
    ) if memory else None
    communication.validate_roles(m.role.role_id for m in members)
    execution = TeamExecution(store, model, members, leader_name, workspace, memory=service, communication=communication)
    if history is not None:
        history.configure(
            enabled=bool(memory and memory.history), days=memory.history_days if memory else Memory.history_days,
            backfill=bool(memory and memory.history_backfill),
        )
    if memories is not None:
        memories.configure_extraction(bool(memory and memory.auto_extract))
    workers: list[QueueWorker] = []
    if service and service.config.auto_extract:
        workers.append(MemoryWorker(store, model, service))
    if semantic and index_queue is not None:
        workers.append(MemoryIndexWorker(index_queue, semantic))
    return AgentScopeSessionManager(
        store, execution.configure, entry_name=leader_name, retryable=execution.retryable,
        bus_factory=bus_factory, signal=signal, approval_preview=approval_preview,
        wait_for_members=True, prepare=execution.prepare, memory_workers=tuple(workers),
    )
