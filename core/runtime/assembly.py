"""独立运行时的装配入口。只有这里选择默认的进程内总线。"""

from collections.abc import Awaitable, Callable

from core.adapters.bus.memory import InMemoryConversationBus
from core.agents.snapshots import AgentSnapshot, ApprovalPreview
from core.domain.jobs import Job
from core.ports.bus import BusFactory, WakeSignal
from core.ports.storage import Storage
from core.session import SessionManager
from core.session.events import SessionEvents
from core.session.queries import SessionQueries

from .engine import AgentFactory, AgentRuntime
from .queue_worker import QueueWorker


class AgentScopeSessionManager(SessionManager):
    """为自定义 Agent 工厂装配默认执行器，复用通用会话的事务与交互逻辑。"""

    def __init__(
        self,
        store: Storage,
        configure_agent: AgentFactory,
        *,
        entry_name: str,
        retryable: Callable[[Job], bool],
        approval_preview: ApprovalPreview | None = None,
        bus_factory: BusFactory | None = None,
        signal: WakeSignal | None = None,
        wait_for_members: bool = False,
        prepare: Callable[[Job], Awaitable[None]] | None = None,
        memory_workers: tuple[QueueWorker, ...] = (),
    ) -> None:
        queries = SessionQueries(
            store, AgentSnapshot.reader(store, approval_preview),
            read_pending=AgentSnapshot.reader(store, approval_preview, pending_only=True),
        )
        events = SessionEvents(
            entry_name, queries.snapshot, bus_factory or InMemoryConversationBus, progress=queries.progress, store=store,
        )
        runtime = AgentRuntime(
            store, configure_agent, get_bus=events.get_bus, snapshot=queries.progress,
            on_recovered=events.publish, retryable=retryable, signal=signal,
            wait_for_members=wait_for_members, prepare=prepare, memory_workers=memory_workers,
        )
        super().__init__(store, runtime, queries, events)
