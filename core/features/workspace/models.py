"""工具结果的公开描述与附件引用。路径和权限始终由存储实现处理。"""

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PureWindowsPath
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


class ArtifactQuotaExceeded(ArtifactError):
    """当前用户完成可用回收后仍无法容纳新文件。"""


class ArtifactScope(StrEnum):
    USER = "user"
    SESSION = "session"
    AGENT = "agent"
    TASK = "task"

    @classmethod
    def parse(cls, value: str) -> "ArtifactScope":
        try:
            return cls(value)
        except (TypeError, ValueError):
            raise ArtifactError("文件访问范围无效。") from None

    def wider_than(self, other: "ArtifactScope") -> bool:
        order = (self.TASK, self.AGENT, self.SESSION, self.USER)
        return order.index(self) > order.index(other)


class ArtifactKind(StrEnum):
    TOOL = "tool"
    INTERMEDIATE = "intermediate"
    DELIVERABLE = "deliverable"
    EVIDENCE = "evidence"
    UPLOAD = "upload"


PROTECTED_KINDS = frozenset({ArtifactKind.DELIVERABLE, ArtifactKind.EVIDENCE, ArtifactKind.UPLOAD})


def validate_name(name: str) -> str:
    """逻辑名称只用于展示，禁止绝对或相对路径、设备名和 Windows 备用数据流。"""
    if not isinstance(name, str) or re.search(r"[\x00-\x1f\x7f]", name):
        raise ArtifactError("文件名必须是文本。")
    name = name.strip()
    if not 1 <= len(name) <= 128 or name.endswith(".") or re.search(r'[\\/:*?"<>|]', name):
        raise ArtifactError("请使用不带路径的文件名，最多 128 个字符。")
    if PureWindowsPath(name).is_reserved():
        raise ArtifactError("不能使用保留设备名。")
    return name


@dataclass(frozen=True)
class ArtifactUsage:
    used_bytes: int
    max_bytes: int
    protected_bytes: int

    @property
    def free_bytes(self) -> int:
        return max(0, self.max_bytes - self.used_bytes)


@dataclass(frozen=True)
class ArtifactQuota:
    """按用户分配字节额度。高水位触发清理，低水位是尽力回收的目标。"""

    max_bytes: int = 256 * 1024 * 1024
    high_watermark: float = 0.90
    low_watermark: float = 0.75

    def __post_init__(self) -> None:
        if type(self.max_bytes) is not int or self.max_bytes < 1:
            raise ValueError("用户存储上限必须是正整数字节数。")
        if (any(type(v) not in (int, float) for v in (self.low_watermark, self.high_watermark))
                or not 0 <= self.low_watermark < self.high_watermark <= 1):
            raise ValueError("水位须满足 0 ≤ 低水位 < 高水位 ≤ 1。")

    def bytes_to_free(self, usage: ArtifactUsage, incoming: int) -> int:
        if incoming and usage.protected_bytes + incoming > self.max_bytes:
            raise ArtifactQuotaExceeded("用户存储额度不足，受保护文件无法回收。请释放空间或调高额度。")
        projected = usage.used_bytes + incoming
        if projected < self.max_bytes * self.high_watermark:
            return 0
        return max(0, projected - int(self.max_bytes * self.low_watermark))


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
    name: str = "result.txt"
    scope: ArtifactScope = ArtifactScope.AGENT
    kind: ArtifactKind = ArtifactKind.TOOL
    pinned: bool = False
    sources: tuple[str, ...] = ()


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
