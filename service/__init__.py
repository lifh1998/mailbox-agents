"""应用用例。常规导入不会加载 AgentScope、数据库驱动或宿主配置。"""

from typing import TYPE_CHECKING

from core.session import SessionConflict
from core.session import SessionManager as ConversationUseCases

from .chat_service import ChatService
from .subscription_service import SubscriptionService
from .task_service import TaskNotFound, TaskService

if TYPE_CHECKING:
    from core import AgentScopeSessionManager as ConversationService
    from core import TeamApp, create_team_service

__all__ = [
    "ChatService", "TaskService", "TaskNotFound", "SubscriptionService", "SessionConflict",
    "ConversationUseCases", "ConversationService", "TeamApp", "create_team_service",
]


def __getattr__(name: str):
    """兼容原有顶层导入。新脚本从 core 导入 TeamApp 或 AgentScopeSessionManager。"""
    if name == "ConversationService":
        from core import AgentScopeSessionManager
        return AgentScopeSessionManager
    if name in {"TeamApp", "create_team_service"}:
        import core
        return getattr(core, name)
    raise AttributeError(name)
