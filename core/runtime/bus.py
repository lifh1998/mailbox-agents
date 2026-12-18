"""兼容旧版总线导入。新代码使用 core.ports.bus 与 core.adapters.bus。"""

from core.ports.bus import (
    HEARTBEAT_SECONDS,
    REPLAY_WINDOW,
    BusFactory,
    ConversationBus,
    EventPublisher,
    WakeSignal,
    event_payload,
)

__all__ = [
    "HEARTBEAT_SECONDS", "REPLAY_WINDOW", "BusFactory", "ConversationBus", "EventPublisher",
    "InMemoryConversationBus", "WakeSignal", "event_payload",
]


def __getattr__(name: str):
    if name == "InMemoryConversationBus":
        from core.adapters.bus.memory import InMemoryConversationBus
        return InMemoryConversationBus
    raise AttributeError(name)
