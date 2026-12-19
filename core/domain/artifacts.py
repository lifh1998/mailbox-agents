"""工具结果的公开描述与附件引用。路径和权限始终由存储实现处理。"""

import re
from dataclasses import dataclass
from typing import Annotated

from pydantic import StringConstraints

MAX_ATTACHMENTS = 8
DEFAULT_INLINE_BYTES = 64 * 1024
DEFAULT_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_TTL_SECONDS = 7 * 86400
DEFAULT_READ_LIMIT = 32
_ID = r"res_[0-9a-f]{32}"
AttachmentId = Annotated[str, StringConstraints(pattern=f"^{_ID}$")]
_LABEL = "\n【结果附件】"
_SUFFIX = re.compile(rf"{_LABEL}{_ID}(?:、{_ID})*\Z")


class ArtifactError(ValueError):
    """错误信息仅包含公开信息，调用方可直接交给模型。"""


@dataclass(frozen=True)
class Artifact:
    result_id: str
    job_id: str
    reply_id: str
    call_id: str
    tool_name: str
    size_bytes: int
    created_at: float
    expires_at: float


def is_artifact_id(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(_ID, value) is not None


def validate_attachments(values: list[str] | None) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_ATTACHMENTS:
        raise ArtifactError(f"每封信最多携带 {MAX_ATTACHMENTS} 个结果附件。")
    if not all(is_artifact_id(item) for item in values):
        raise ArtifactError("结果附件标识无效。")
    if len(set(values)) != len(values):
        raise ArtifactError("同一封信不能重复发送相同的结果附件。")
    return list(values)


def attachment_note(values: list[str]) -> str:
    return _LABEL + "、".join(values) if values else ""


def without_attachments(hint: str) -> str:
    """计划依赖传递正文时移除收件人的附件目录，授权转发另行处理。"""
    return _SUFFIX.sub("", hint)
