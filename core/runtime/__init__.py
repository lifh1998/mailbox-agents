"""运行时的公共接口。旧存储入口只在被明确请求时加载。"""

from core.ports.bus import REPLAY_WINDOW, ConversationBus
from core.ports.session import ConversationReader, ConversationStore, JobRuntime, SessionSnapshot

__all__ = [
    "ConversationBus", "InMemoryConversationBus", "REPLAY_WINDOW", "SQLiteStorage", "Storage",
    "ConversationReader", "ConversationStore", "JobRuntime", "SessionSnapshot",
]


def __getattr__(name: str):
    if name == "InMemoryConversationBus":
        from core.adapters.bus.memory import InMemoryConversationBus
        return InMemoryConversationBus
    if name == "Storage":
        from core.ports.storage import Storage
        return Storage
    if name == "SQLiteStorage":
        from .sqlite_storage import SQLiteStorage
        return SQLiteStorage
    raise AttributeError(name)
