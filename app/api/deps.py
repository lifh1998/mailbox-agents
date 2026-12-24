"""路由依赖、会话键和 SSE 编码。"""

import json
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi import Path as PathParam
from fastapi import Query, Request

from app.service import ChatService, Services, SubscriptionService, TaskService, WorkspaceService
from core.contracts.identity import DEFAULT_USER_ID, USER_ID_PATTERN, conversation_key

# 会话 ID 只接受单个路径段，保留双冒号作为框架角色分隔符。
SessionId = Annotated[str, PathParam(min_length=1, max_length=100, pattern=r"^(?:[^:]|:[^:])*:?$")]
UserId = Annotated[str | None, Query(pattern=USER_ID_PATTERN, description="演示模式可选。启用认证后须与登录身份一致。")]


async def scoped_session(request: Request, session_id: SessionId, user_id: UserId = None) -> str:
    """认证模式的用户由服务端绑定。演示模式兼容旧版查询参数和 JSON 身份。"""
    verified = request.state.user_id
    if len(request.query_params.getlist("user_id")) > 1:
        raise HTTPException(422, "不能重复指定用户 ID。")
    if request.method == "POST" and await request.body():
        try:
            body = await request.json()
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(422, "请求体必须是有效的 JSON。") from exc
        if isinstance(body, dict) and "user_id" in body:
            if verified is not None and body["user_id"] != verified:
                raise HTTPException(403, "用户身份不匹配。")
            if user_id is not None and user_id != body["user_id"]:
                raise HTTPException(422, "请求体与查询参数的用户 ID 不一致。")
            user_id = body["user_id"]
            if user_id is None:
                raise HTTPException(422, "用户 ID 不能为空。")
    if verified is not None:
        user_id = verified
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


def get_services(request: Request) -> Services:
    return request.app.state.services


def get_chat(request: Request) -> ChatService:
    return get_services(request).chat


def get_tasks(request: Request) -> TaskService:
    return get_services(request).tasks


def get_subscriptions(request: Request) -> SubscriptionService:
    return get_services(request).subscriptions


def get_workspace(request: Request) -> WorkspaceService:
    return get_services(request).workspace


Chat = Annotated[ChatService, Depends(get_chat)]
Tasks = Annotated[TaskService, Depends(get_tasks)]
Subscriptions = Annotated[SubscriptionService, Depends(get_subscriptions)]
Workspace = Annotated[WorkspaceService, Depends(get_workspace)]
