"""装配时一次性解析存储能力。兼容旧记忆驱动，运行中按明确端口工作。"""

from dataclasses import dataclass

from core.domain.memory import Memory
from core.ports.memory import MemoryStore
from core.ports.memory_conflicts import ConflictScope
from core.ports.memory_history import HistoryStore
from core.ports.memory_index import MemoryIndexQueue
from core.ports.memory_usage import MemoryUsage


@dataclass(frozen=True)
class MemoryResources:
    store: MemoryStore
    index_queue: MemoryIndexQueue | None = None
    history: HistoryStore | None = None
    usage: MemoryUsage | None = None
    scope: ConflictScope | None = None

    @classmethod
    def for_storage(cls, storage: object) -> "MemoryResources | None":
        store = getattr(storage, "memories", None)
        return cls.from_store(store) if store is not None else None

    @classmethod
    def from_store(cls, store: MemoryStore) -> "MemoryResources":
        return cls(
            store=store, index_queue=getattr(store, "index_queue", None),
            history=getattr(store, "history", None), usage=getattr(store, "usage", None),
            scope=store if isinstance(store, ConflictScope) else None,
        )

    def configure(self, policy: Memory | None, *, semantic: bool) -> None:
        if semantic and self.index_queue is None:
            raise TypeError("语义召回需要支持 index_queue 的记忆存储。")
        if policy and policy.history and self.history is None:
            raise TypeError("历史检索需要支持 history 的记忆存储驱动。")
        if policy and policy.detect_conflicts and self.scope is None:
            raise TypeError("冲突判别需要存储提供 scope_stamp，旧驱动可设置 detect_conflicts=False。")
        if self.history is not None:
            self.history.configure(
                enabled=bool(policy and policy.history),
                days=policy.history_days if policy else Memory.history_days,
                backfill=bool(policy and policy.history_backfill),
            )
        self.store.configure_extraction(bool(policy and policy.auto_extract))
