"""执行项及根任务的状态聚合规则。"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from .identity import MemberIdentity, conversation_parts, member_key

MAX_ATTEMPTS = 3
TERMINAL = frozenset({"succeeded", "failed", "interrupted", "cancelled"})


class JobConflict(Exception):
    """任务请求与已保存的状态冲突。"""


class JobStopped(Exception):
    """当前执行已经不具备写入权。"""


@dataclass(frozen=True)
class Job:
    job_id: str
    root_job_id: str
    conversation_id: str
    actor_session_key: str | None
    kind: str
    status: str
    turn_id: str
    input_json: str
    inbox_seq: int | None
    reply_id: str | None
    attempts: int
    input_bound: bool
    last_error: str | None
    cancel_requested: bool
    effect_committed: bool
    owner_id: str | None
    lease_until: float | None
    resume_kind: str | None = None
    # 从身份表投影，不复制到任务行。邮箱、租约与文件授权继续使用原始 actor_session_key。
    identity: MemberIdentity | None = None

    @property
    def user_id(self) -> str:
        return conversation_parts(self.conversation_id)[0]

    @property
    def session_id(self) -> str:
        """对外显示的会话标识。存储及调度使用 conversation_id。"""
        return conversation_parts(self.conversation_id)[1]

    @property
    def is_assistance(self) -> bool:
        return self.kind == "assistance"

    @property
    def resuming(self) -> bool:
        return self.resume_kind is not None or self.kind in {"decision", "answer"}

    @property
    def answering(self) -> bool:
        return self.resume_kind == "clarification" if self.resume_kind else self.kind == "answer"

    @property
    def deciding(self) -> bool:
        return self.resume_kind == "approval" if self.resume_kind else self.kind == "decision"

    @property
    def payload(self) -> dict:
        return json.loads(self.input_json)

    @property
    def is_member(self) -> bool:
        return self.actor_session_key is not None and self.actor_session_key != self.conversation_id

    @property
    def member_name(self) -> str | None:
        if self.identity:
            return self.identity.name
        if not self.actor_session_key or not self.is_member:
            return None
        return self.actor_session_key.removeprefix(member_key(self.conversation_id, ""))

    @property
    def display_actor_key(self) -> str | None:
        if self.identity:
            return member_key(self.conversation_id, self.identity.name)
        return self.actor_session_key

    def can_resume(self, retryable: bool) -> bool:
        """已提交的效果只恢复后续处理，未提交的执行项必须符合重试策略。"""
        return self.effect_committed or (retryable and self.attempts < MAX_ATTEMPTS)

    def reply_ready(self, family: Sequence["Job"]) -> bool:
        """调度和合并回信遵循相同边界。已结算仅表示可读，失败仍由根任务汇总。"""
        siblings = (item for item in family if item.root_job_id == self.root_job_id)
        if source_id := self.payload.get("source_job_id"):
            return any(item.job_id == source_id and item.status in TERMINAL for item in siblings)
        # 早期回信缺少来源，保守等待本任务全部专家结束。
        return all(not item.is_member or item.status in TERMINAL for item in siblings)

    def should_interrupt_plan(self, children: Sequence["Job"]) -> bool:
        return self.payload.get("mode") == "plan" and (
            self.cancel_requested or any(
                not job.is_assistance and job.status in {"failed", "interrupted", "cancelled"} for job in children
            )
        )

    def aggregate_status(self, children: Sequence["Job"]) -> str:
        """根任务优先显示尚未结束的动作，其次显示交互断点，最后归并终态。"""
        # 协助失败只作为原分工的输入。未结束的助手仍参与停止与活跃状态计算。
        states = {job.status for job in children if not job.is_assistance or job.status not in TERMINAL}
        if self.cancel_requested:
            return "cancelling" if "running" in states else "cancelled"
        if states & {"running", "waiting_assistance"} or any(
            job.resuming and job.status == "queued" for job in children
        ):
            return "running"
        if "waiting_user_input" in states:
            return "waiting_user_input"
        if "waiting_approval" in states:
            return "waiting_approval"
        if "queued" in states:
            return "running" if any(job.attempts for job in children) else "queued"
        if "failed" in states:
            return "failed"
        if states & {"interrupted", "cancelled"}:
            return "interrupted"
        return "succeeded"


class JobReader(Protocol):
    def get_job(self, job_id: str) -> Job | None: ...
