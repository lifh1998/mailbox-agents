"""驱动无关的投递用例。调用方在同一工作单元内提供已加锁的仓储。"""

from dataclasses import dataclass
from time import time
from typing import Protocol

from core.contracts.identity import MEMBER_SEP, member_key
from core.contracts.jobs import Job, JobConflict
from core.contracts.outcomes import MemberReport, Resolution, Target
from core.contracts.tracing import job_span
from core.features.workspace.models import attachment_note, validate_attachments

from .coordination import DelegationPolicy


@dataclass(frozen=True)
class OutgoingMail:
    dest: str
    source: str
    hint: str
    operation_key: str
    final_delivery: bool = False
    step_id: str | None = None
    report_kind: str = "result"
    target: Target | None = None
    targets: list[Target] | None = None
    report: MemberReport | None = None
    resolution: Resolution | None = None
    assignment_no: int | None = None
    review_required: bool = False
    query_key: str | None = None
    attachments: list[str] | None = None

    def validate(self, job: Job) -> None:
        if job.is_assistance:
            raise JobConflict("协助不能向其他角色派发工作或代替正式分工回信。")
        if self.dest != job.conversation_id:
            prefix = member_key(job.conversation_id, "")
            suffix = self.dest.removeprefix(prefix)
            if not self.dest.startswith(prefix) or not suffix or MEMBER_SEP in suffix:
                raise JobConflict("信件只能投递到同会话的正式角色。")

    def payload(self, job: Job, files: list[str]) -> dict:
        result = {}
        if files:
            result["attachments"] = files
        if self.final_delivery:
            kind = self.report.status if self.report else self.report_kind
            rejected = job.payload.get("approved") is False
            result.update(source_job_id=job.job_id, report_kind="rejected" if rejected else kind,
                          step_id=job.payload.get("step_id"), reported_at=time())
            if self.report:
                result["report"] = self.report.model_dump()
            if self.resolution and not rejected:
                result["resolution"] = self.resolution.model_dump()
            return result
        if self.step_id:
            result["step_id"] = self.step_id
        if self.target:
            result["target"] = self.target
        if self.targets:
            result["targets"] = self.targets
        if self.assignment_no is not None:
            result["assignment_no"] = self.assignment_no
        if self.review_required:
            result["review_required"] = True
        if self.query_key:
            result["query_key"] = self.query_key
        return result


class DeliveryJournal(Protocol):
    """以下操作必须共用一次提交。投递键冲突时 append 返回 None。"""

    def contains(self, root: str, key: str) -> bool: ...
    def count(self, root: str) -> int: ...
    def authorize(self, job: Job, files: list[str]) -> None: ...
    def append(self, job: Job, mail: OutgoingMail, text: str) -> int | None: ...
    def schedule(self, job: Job, dest: str, seq: int, payload: dict) -> Job: ...
    def record(self, job: Job, kind: str, content: str, **options) -> None: ...
    def mark_delivered(self, job: Job) -> None: ...


@dataclass(frozen=True)
class MailboxDelivery:
    journal: DeliveryJournal

    def deliver(self, job: Job, mail: OutgoingMail, *, mode: str) -> bool:
        mail.validate(job)
        files = validate_attachments(mail.attachments)
        if files:
            self.journal.authorize(job, files)
        root = job.root_job_id
        if self.journal.contains(root, mail.operation_key):
            return False
        if mail.dest != job.conversation_id and mode != "plan":
            DelegationPolicy.require_capacity(self.journal.count(root))
        seq = self.journal.append(job, mail, mail.hint + attachment_note(files))
        if seq is None:
            return False
        payload = mail.payload(job, files)
        delivery = self.journal.schedule(job, mail.dest, seq, payload)
        self.journal.record(
            job, "report" if mail.final_delivery else "assignment",
            mail.report.render() if mail.report else mail.hint, actor=mail.source,
            name=delivery.member_name or "Leader", key=f"mail:{mail.operation_key}", step_id=mail.step_id,
            status=mail.report.status if mail.report else None, links=[job_span(delivery.job_id)],
            attributes={"mail_seq": seq},
        )
        if mail.final_delivery:
            if mail.resolution and "resolution" in payload:
                self.journal.record(job, "resolve", mail.hint, actor="Leader", name=mail.resolution.call_id,
                                    key=f"resolve:{mail.operation_key}")
            self.journal.mark_delivered(job)
        return True
