"""会话键与共享字段约束。"""

from typing import Annotated

from pydantic import StringConstraints

AnswerText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


MEMBER_SEP = "::"


def member_key(conversation: str, name: str) -> str:
    return f"{conversation}{MEMBER_SEP}{name}"


def parse_key(key: str) -> tuple[str, str | None]:
    """入口会话键没有专家后缀，返回的专家名为空。"""
    conversation, sep, name = key.partition(MEMBER_SEP)
    return conversation, name if sep else None
