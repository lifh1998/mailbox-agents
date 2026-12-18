"""路由依赖、会话键和 SSE 编码。"""

import json
from typing import Annotated

from fastapi import Depends
from fastapi import Path as PathParam
from fastapi import Request

from service import ChatService, SubscriptionService, TaskService

# 会话 ID 直接用作 SQLite 主键和 URL 路径段，限制长度防止异常输入
SessionId = Annotated[str, PathParam(min_length=1, max_length=100, pattern=r"^(?:[^:]|:[^:])*:?$")]

SSE_HEADERS = {
    # 禁止任何中间层缓存事件流；X-Accel-Buffering 专门关掉 nginx 的响应缓冲
    # （SSE 被 nginx 攒批会导致"流式不流"）
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def sse_frame(event: dict) -> str:
    """把一个协议事件序列化成 SSE 帧。id 行是重连时 Last-Event-ID 的来源。"""
    if event.get("type") == "ping":
        # 心跳走注释帧：浏览器忽略内容，但连接保持活跃
        return ": ping\n\n"
    return (
        f"id: {event['id']}\n"
        f"event: {event['type']}\n"
        f"data: {json.dumps(event['data'], ensure_ascii=False)}\n\n"
    )


def get_chat(request: Request) -> ChatService:
    return request.app.state.services.chat


def get_tasks(request: Request) -> TaskService:
    return request.app.state.services.tasks


def get_subscriptions(request: Request) -> SubscriptionService:
    return request.app.state.services.subscriptions


Chat = Annotated[ChatService, Depends(get_chat)]
Tasks = Annotated[TaskService, Depends(get_tasks)]
Subscriptions = Annotated[SubscriptionService, Depends(get_subscriptions)]
