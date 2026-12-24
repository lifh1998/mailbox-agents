"""HTTP 入口可调用的应用服务。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from core.features.session.lifecycle import SessionConflict

from .chat_service import ChatService
from .subscription_service import SubscriptionService
from .task_service import TaskNotFound, TaskService
from .workspace_service import WorkspaceService

__all__ = [
    "Services", "ChatService", "TaskService", "SubscriptionService", "WorkspaceService",
    "SessionConflict", "TaskNotFound",
]


@dataclass(frozen=True)
class Services:
    chat: ChatService
    tasks: TaskService
    subscriptions: SubscriptionService
    workspace: WorkspaceService
    ready: Callable[[], Awaitable[bool]]
