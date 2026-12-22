"""执行事件的公开内容和 AgentScope 快照采集。"""

from abc import ABC, abstractmethod
from typing import Unpack

from agentscope.state import AgentState

from core.agents.messages import visible_block
from core.domain.disclosure import public_text
from core.domain.jobs import Job
from core.domain.tracing import SpanFields

# 元数据只能补充公开指标和关联标识，禁止透传 SDK 或供应商的任意 metadata。
_ATTRIBUTES = frozenset({
    "model", "round", "error_type", "finish_reason", "usage_reported", "input_tokens", "output_tokens",
    "tool_call_id", "count", "record_count", "reused", "mail_seq", "retry_of", "action",
})


class ExecutionHistory(ABC):
    def record(
        self, job: Job, kind: str, content: str, *, name: str | None = None, key: str | None = None,
        actor: str | None = None, step_id: str | None = None, **span: Unpack[SpanFields],
    ) -> None:
        """所有驱动使用相同的脱敏规则、专家名和事件幂等键。"""
        scope = f"{job.job_id}:{job.turn_id}" if job.resume_kind else job.job_id
        if attributes := span.get("attributes"):
            span["attributes"] = {
                field: public_text(value) if isinstance(value, str) else value
                for field, value in attributes.items()
                if field in _ATTRIBUTES and isinstance(value, (str, bool, float, int))
            }
        if span.get("duration_ms") is not None:
            span["duration_ms"] = round(span["duration_ms"], 3)
        self._append(
            job, kind, public_text(content), actor=actor or job.member_name or "Leader",
            name=name, step_id=step_id or job.payload.get("step_id"),
            key=key or f"{scope}:{job.attempts}:{kind}", **span,
        )

    @abstractmethod
    def _append(
        self, job: Job, kind: str, content: str, *,
        actor: str, name: str | None, step_id: str | None, key: str, **span: Unpack[SpanFields],
    ) -> None:
        """在调用方事务内按根任务与 key 去重写入。"""

    def capture(self, job: Job, state: AgentState) -> None:
        reply = state.get_reply_message()
        if not reply or reply.metadata.get("root_job_id") != job.root_job_id:
            return
        for block in reply.content:
            if event := visible_block(reply.id, block):
                self.record(job, event.kind, event.content, **event.options)
