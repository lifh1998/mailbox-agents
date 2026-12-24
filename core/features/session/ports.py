"""会话用例依赖的最小接口。不暴露模型、调度器、数据库连接或框架消息。"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from core.contracts.interactions import InteractionKind, InteractionReader
from core.contracts.jobs import Job, JobReader
from core.contracts.sessions import (
    AssistanceView,
    ChatMessage,
    ExecutionEvent,
    MessagePage,
    PendingApproval,
    PendingQuestion,
)
from core.contracts.work import Transactional
from core.features.orchestration.ports import PlanReader


class JobRuntime(Protocol):
    def start(self) -> None: ...
    async def notify(self) -> None: ...
    def request_stop(self) -> None: ...
    async def shutdown(self) -> None: ...


class SessionSnapshot(Protocol):
    @property
    def reply_id(self) -> str | None: ...
    @property
    def waiting(self) -> bool: ...

    def messages(self, report_ids: set[str]) -> list[ChatMessage]: ...
    def question(self, root_id: str) -> PendingQuestion | None: ...
    def approval(self, root_id: str | None = None) -> PendingApproval | None: ...
    def approval_calls(self) -> dict[str, str]: ...


SnapshotReader = Callable[[str], SessionSnapshot]


class HistoryReader(Protocol):
    def report_ids(self, conversation: str) -> set[str]: ...
    def events(self, root_id: str, after: int, limit: int) -> list[ExecutionEvent]: ...


@dataclass(frozen=True)
class SessionJobWindow:
    """会话快照所需的活动根、近期结束的根、未结束的工作项和曾经委派的根 ID。"""

    ongoing: tuple[Job, ...]
    recent: tuple[Job, ...]
    work: tuple[Job, ...]
    delegated: frozenset[str]


@runtime_checkable
class SessionWindowReader(Protocol):
    """可选的有界读取能力。各组按最新优先返回，历史查询独立于此窗口。"""

    def session_window(self, conversation: str, *, recent_limit: int) -> SessionJobWindow: ...


@runtime_checkable
class MessagePageReader(Protocol):
    """驱动可按序号返回已投影消息。旧状态尚未建立投影时返回 None。"""

    def prepare_messages(self, session_id: str) -> None: ...
    def message_page(self, session_id: str, *, before: int | None, limit: int) -> MessagePage | None: ...
    def roots_by_id(self, conversation: str, ids: tuple[str, ...]) -> list[Job]: ...


@runtime_checkable
class AssistanceReader(Protocol):
    """按当前会话的有限任务窗口一次读取协助关系。"""

    def assistance_for(self, conversation: str, root_ids: tuple[str, ...]) -> dict[str, list[AssistanceView]]: ...


class ConversationReader(JobReader, Protocol):
    @property
    def interactions(self) -> InteractionReader: ...
    @property
    def history(self) -> HistoryReader: ...
    @property
    def plans(self) -> PlanReader: ...

    def read_snapshot(self) -> AbstractContextManager[None]: ...
    def session_jobs(self, conversation: str, *, roots: bool = False) -> list[Job]: ...
    def children(self, job: Job) -> list[Job]: ...
    def active_root(self, conversation: str) -> Job | None: ...
    def decision_job(self, conversation: str, reply_id: str) -> Job | None: ...


class ConversationStore(ConversationReader, Transactional, Protocol):
    def request_job(self, conversation: str, kind: str, request_id: str | None) -> Job | None: ...
    def waiting_job(self, conversation: str, reply_id: str) -> Job | None: ...
    def previous_response(self, conversation: str, kind: InteractionKind, reply_id: str,
                          call_id: str | None, request_id: str | None, payload: dict) -> Job | None: ...
    def enqueue_answer(self, parked: Job, payload: dict, request_id: str | None) -> Job: ...
    def enqueue_message(self, conversation: str, text: str, request_id: str | None, mode: str = "react") -> Job: ...
    def enqueue_decision(
        self, conversation: str, reply_id: str, approved: bool, request_id: str | None, *,
        tool_call_id: str | None = None,
    ) -> Job: ...
    def cancel_job(self, job: Job) -> None: ...
