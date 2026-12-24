"""独立运行时的装配入口。只有这里选择默认的进程内总线。"""

from collections.abc import Awaitable, Callable

from core.adapters.bus.memory import InMemoryConversationBus
from core.contracts.bus import BusFactory, WakeSignal
from core.contracts.jobs import Job
from core.features.session.manager import SessionManager
from core.features.session.queries import SessionQueries
from core.features.session.subscriptions import SessionEvents
from core.runtime.engine import AgentFactory, AgentRuntime, BackgroundService
from core.runtime.snapshots import AgentSnapshot, ApprovalPreview
from core.runtime.storage import Storage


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
        background: tuple[BackgroundService, ...] = (),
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
            wait_for_members=wait_for_members, prepare=prepare, background=background,
        )
        super().__init__(store, runtime, queries, events)
