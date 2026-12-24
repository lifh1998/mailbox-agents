"""公开的用户、会话标识与存储使用的唯一会话键之间的转换。"""

import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass
from typing import Annotated

from pydantic import StringConstraints

AnswerText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


MEMBER_SEP = "::"
DEFAULT_USER_ID = "local-user"
USER_ID_PATTERN = r"^[\w-][\w.-]{0,63}$"
# 保留前缀包含路径分隔符，公开会话 ID 无法伪装内部键。
_SCOPED = "~u/"


@dataclass(frozen=True)
class MemberIdentity:
    """role_id 是身份。首次登记时的邮箱后缀永久不变，name 仅表示当前展示名。"""

    role_id: str
    name: str
    address: str

    def __post_init__(self) -> None:
        for value in (self.role_id, self.name, self.address):
            if (not isinstance(value, str) or not 1 <= len(value) <= 256 or value != value.strip()
                    or MEMBER_SEP in value or not value.isprintable()):
                raise ValueError("专家的角色 ID、名称及原邮箱名称必须是有效且非空的标识。")


def conversation_key(user_id: str, session_id: str) -> str:
    """在受理入口确定唯一存储键，沿用原本地用户的历史记录。"""
    if not isinstance(user_id, str) or not re.fullmatch(USER_ID_PATTERN, user_id):
        raise ValueError("用户 ID 格式无效。")
    if (not isinstance(session_id, str) or not 1 <= len(session_id) <= 100 or not session_id.strip()
            or MEMBER_SEP in session_id or "/" in session_id or session_id in {".", ".."}):
        raise ValueError("会话 ID 格式无效。")
    if user_id == DEFAULT_USER_ID:
        return session_id
    # 编码会话名避免用户可见符号影响专家会话分隔符。
    encoded = urlsafe_b64encode(session_id.encode("utf-8")).decode("ascii")
    return f"{_SCOPED}{user_id}/{encoded}"


def conversation_parts(key: str) -> tuple[str, str]:
    """从持久任务中找回用户和公开会话名，后台执行不依赖当前 HTTP 请求。"""
    if not key.startswith(_SCOPED):
        return DEFAULT_USER_ID, key
    user, _, encoded = key[len(_SCOPED):].partition("/")
    return user, urlsafe_b64decode(encoded).decode("utf-8")


def public_actor_key(key: str | None) -> str | None:
    if not key or not key.startswith(_SCOPED):
        return key
    conversation, sep, member = key.partition(MEMBER_SEP)
    return conversation_parts(conversation)[1] + sep + member


def member_key(conversation: str, name: str) -> str:
    return f"{conversation}{MEMBER_SEP}{name}"


def parse_key(key: str) -> tuple[str, str | None]:
    """入口会话键没有专家后缀，返回的专家名为空。"""
    conversation, sep, name = key.partition(MEMBER_SEP)
    return conversation, name if sep else None
