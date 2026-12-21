"""执行事件的关联信息。标识由执行项和 SDK 调用确定，跨审批恢复保持一致。"""

from collections.abc import Mapping, Sequence
from typing import TypedDict

Attribute = str | bool | int | float


class SpanFields(TypedDict, total=False):
    span_id: str
    parent_span_id: str | None
    links: Sequence[str]
    duration_ms: float | None
    status: str | None
    attributes: Mapping[str, Attribute]
    timestamp: float


class TraceOptions(SpanFields, total=False):
    name: str | None
    key: str | None


def job_span(job_id: str) -> str:
    return f"job:{job_id}"


def tool_span(reply_id: str, call_id: str) -> str:
    return f"tool:{reply_id}:{call_id}"
