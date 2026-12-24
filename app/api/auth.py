"""HTTP 入口的服务端身份。浏览器通过同源 Basic 认证访问页面、接口和事件流。"""

import base64
import json
import re
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core.contracts.identity import USER_ID_PATTERN

_CHALLENGE = 'Basic realm="Mailbox Agents", charset="UTF-8"'
_PROBES = {"/health/live", "/health/ready"}


def _credentials(path: Path) -> dict[str, bytes]:
    """只接受非空的用户 ID 到随机令牌摘要映射。拒绝 JSON 重复键。"""
    def parse(pairs: list[tuple[str, object]]) -> dict[str, bytes]:
        result = {}
        for user, digest in pairs:
            if (user in result or not re.fullmatch(USER_ID_PATTERN, user)
                    or not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
                raise ValueError
            result[user] = bytes.fromhex(digest)
        return result

    try:
        users = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=parse)
        if not isinstance(users, dict) or not users:
            raise ValueError
        return users
    except (ValueError, OSError, RecursionError):
        raise ValueError("TEAM_AUTH_FILE 须为可读的非空 JSON 对象，用户 ID 对应 SHA-256 十六进制摘要。") from None


def _authenticate(request: Request, users: dict[str, bytes]) -> str | None:
    headers = request.headers.getlist("authorization")
    if len(headers) != 1:
        return None
    scheme, _, encoded = headers[0].partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        name, _, token = base64.b64decode(encoded, validate=True).partition(b":")
        user = name.decode("utf-8")
    except ValueError:
        return None
    expected = users.get(user)
    valid = compare_digest(sha256(token).digest(), expected or bytes(32))
    return user if valid and token and expected is not None else None


def _origin(value: str) -> tuple[str, str, int]:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError
    default = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname, parsed.port if parsed.port is not None else default


def _same_origin(request: Request) -> bool:
    # Basic 凭据可能由浏览器自动携带。无浏览器来源头的命令行客户端仍可调用。
    if any(site != "same-origin" for site in request.headers.getlist("sec-fetch-site")):
        return False
    origins = request.headers.getlist("origin") or request.headers.getlist("referer")
    if not origins:
        return True
    try:
        return len(origins) == 1 and _origin(origins[0]) == _origin(str(request.url))
    except ValueError:
        return False


class IdentityMiddleware:
    """在读取请求体前统一鉴权，直接转发 ASGI 消息以保留 SSE 流式行为。"""

    def __init__(self, app: ASGIApp, path: Path | None):
        self.app = app
        self.users = _credentials(path) if path is not None else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _PROBES:
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        user = None
        if self.users is not None:
            user = _authenticate(request, self.users)
            if user is None:
                challenge = JSONResponse({"detail": "请先验证身份。"}, status_code=401,
                                         headers={"WWW-Authenticate": _CHALLENGE, "Cache-Control": "no-store"})
                await challenge(scope, receive, send)
                return
            if any(value != user for value in request.query_params.getlist("user_id")):
                await JSONResponse({"detail": "用户身份不匹配。"}, 403)(scope, receive, send)
                return
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not _same_origin(request):
            await JSONResponse({"detail": "不能跨站提交请求。"}, 403)(scope, receive, send)
            return
        request.state.user_id = user

        async def private_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, private_response if user else send)


def register_identity(app: FastAPI, path: Path | None) -> None:
    app.add_middleware(IdentityMiddleware, path=path)

    @app.get("/api/identity")
    async def identity(request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        user = request.state.user_id
        return {"authenticated": user is not None, "user_id": user}
