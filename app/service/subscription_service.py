"""按客户端游标订阅，连接退出时释放对应的监听器。"""

from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import TypeVar

from core.features.session.subscriptions import SessionEvents

Frame = TypeVar("Frame")


@dataclass(frozen=True)
class SubscriptionService:
    events: SessionEvents

    async def stream(
        self, session_id: str, cursor: str, encode: Callable[[dict], Frame],
    ) -> AsyncIterator[Frame]:
        """客户端负责选择编码。关闭当前流不会关闭同一会话的其他订阅或停止后台任务。"""
        async with aclosing(self.events.subscribe(session_id, cursor)) as source:
            async for event in source:
                yield encode(event)
