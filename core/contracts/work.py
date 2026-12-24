"""可选的异步存储入口。旧驱动保留原线程和无参数事务契约。"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import partial
from typing import ParamSpec, Protocol, TypeVar, runtime_checkable

P = ParamSpec("P")
T = TypeVar("T")


class Transactional(Protocol):
    def transaction(self) -> AbstractContextManager[None]: ...


@runtime_checkable
class AsyncStorage(Protocol):
    async def run_sync(self, work: Callable[[], T]) -> T:
        """在同一个工作线程执行整个同步用例，返回时已提交或回滚。"""
        ...


@runtime_checkable
class ConversationTransactions(Protocol):
    def conversation_transaction(self, conversation: str) -> AbstractContextManager[None]: ...


async def run_storage(store: object, operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    if isinstance(store, AsyncStorage):
        return await store.run_sync(partial(operation, *args, **kwargs))
    return operation(*args, **kwargs)


def conversation_transaction(store: Transactional, conversation: str) -> AbstractContextManager[None]:
    if isinstance(store, ConversationTransactions):
        return store.conversation_transaction(conversation)
    return store.transaction()
