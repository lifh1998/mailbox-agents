"""路由依赖、会话键和 SSE 编码。"""

import json
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi import Path as PathParam
from fastapi import Query, Request

from core.domain.identity import DEFAULT_USER_ID, USER_ID_PATTERN, conversation_key
from service import ChatService, SubscriptionService, TaskService

# 会话 ID 只接受单个路径段，保留双冒号作为框架角色分隔符。
SessionId = Annotated[str, PathParam(min_length=1, max_length=100, pattern=r"^(?:[^:]|:[^:])*:?$")]
UserId = Annotated[str | None, Query(pattern=USER_ID_PATTERN, description="演示用户标识，省略时使用 local-user。")]


async def scoped_session(request: Request, session_id: SessionId, user_id: UserId = None) -> str:
    """用户仅由客户端声明，不提供身份认证。上线时应在此改用服务端已验证的身份。"""
    if len(request.query_params.getlist("user_id")) > 1:
        raise HTTPException(422, "不能重复指定用户 ID。")
    if request.method == "POST" and await request.body():
        try:
            body = await request.json()
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(422, "请求体必须是有效的 JSON。") from exc
        if isinstance(body, dict) and "user_id" in body:
            if user_id is not None and user_id != body["user_id"]:
                raise HTTPException(422, "请求体与查询参数的用户 ID 不一致。")
            user_id = body["user_id"]
            if user_id is None:
                raise HTTPException(422, "用户 ID 不能为空。")
    try:
        return conversation_key(DEFAULT_USER_ID if user_id is None else user_id, session_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


SessionKey = Annotated[str, Depends(scoped_session)]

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
