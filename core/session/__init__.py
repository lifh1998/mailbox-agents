"""独立于 AgentScope、存储驱动和 HTTP 的会话控制。"""

from .lifecycle import SessionConflict
from .manager import SessionManager

__all__ = ["SessionManager", "SessionConflict"]
