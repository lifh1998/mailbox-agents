"""独立会话入口。通过组合共享快照与执行控制，允许接入其他调度实现。"""

from collections.abc import AsyncIterator

from core.contracts.bus import ConversationBus
from core.contracts.jobs import Job
from core.contracts.sessions import Answer, Decision, ExecutionEvent, JobView, Mode, SessionView, TurnAccepted
from core.contracts.work import conversation_transaction, run_storage

from .interaction import InteractionManager
from .lifecycle import SessionConflict, SessionLifecycle
from .ports import ConversationStore, JobRuntime
from .queries import SessionQueries
from .subscriptions import SessionEvents
from .tasks import TaskManager


class SessionManager:
    def __init__(
        self, store: ConversationStore, runtime: JobRuntime, queries: SessionQueries, events: SessionEvents,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.queries = queries
        self.lifecycle = SessionLifecycle(runtime, events)
        self.interactions = InteractionManager(store, queries.read_pending, self.lifecycle)
        self.tasks = TaskManager(store, queries, self.lifecycle)
        self.subscriptions = events

    def start(self) -> None:
        self.runtime.start()

    async def shutdown(self) -> None:
        await self.lifecycle.shutdown()

    def get(self, session_id: str) -> SessionView:
        return self.queries.get_session(session_id)

    async def submit(
        self, session_id: str, message: str, request_id: str | None = None, mode: Mode = "react",
    ) -> TurnAccepted:
        job = await run_storage(self.store, self._submit, session_id, message, request_id, mode)
        return await self.lifecycle.accept(job)

    def _submit(self, session_id: str, message: str, request_id: str | None, mode: Mode) -> Job:
        with conversation_transaction(self.store, session_id):
            if self.store.request_job(session_id, "message", request_id) is None:
                if self.store.active_root(session_id):
                    raise SessionConflict("当前会话还有未结束的任务，请先完成或停止它。")
                if self.queries.read_pending(session_id).waiting:
                    raise SessionConflict("请先处理当前问题或审批。")
            return self.store.enqueue_message(session_id, message, request_id, mode)

    # 旧脚本仍可用扁平的会话接口，所有写操作共用上面的事务边界。
    async def ask(
        self, conversation: str, text: str, request_id: str | None = None, mode: Mode = "react",
    ) -> TurnAccepted:
        return await self.submit(conversation, text, request_id, mode)

    def get_session(self, conversation: str) -> SessionView:
        return self.get(conversation)

    async def answer(self, conversation: str, answer: Answer) -> TurnAccepted:
        return await self.interactions.answer(conversation, answer)

    async def decide(self, conversation: str, decision: Decision) -> TurnAccepted:
        return await self.interactions.decide(conversation, decision)

    async def cancel(self, conversation: str, job_id: str) -> JobView | None:
        return await self.tasks.cancel(conversation, job_id)

    def get_job(self, conversation: str, job_id: str) -> JobView | None:
        return self.tasks.get(conversation, job_id)

    def list_jobs(self, conversation: str) -> list[JobView]:
        return self.tasks.list_jobs(conversation)

    def job_events(
        self, conversation: str, root_id: str, after: int = 0, limit: int = 100,
    ) -> list[ExecutionEvent] | None:
        return self.tasks.history(conversation, root_id, after, limit)

    def get_bus(self, conversation: str) -> ConversationBus:
        return self.subscriptions.get_bus(conversation)

    def events(self, conversation: str, cursor: str = "") -> AsyncIterator[dict]:
        return self.subscriptions.subscribe(conversation, cursor)
