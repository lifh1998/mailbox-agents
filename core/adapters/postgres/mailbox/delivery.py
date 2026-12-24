"""将信件、元数据、附件和执行项登记到当前 PostgreSQL 事务。"""

from dataclasses import dataclass

from core.contracts.jobs import Job
from core.features.mailbox import OutgoingMail

from ..execution.history import PostgreSQLHistory
from ..execution.jobs import JobRepository
from ..workspace.store import PostgreSQLArtifactStore
from .inbox import InboxRepository


@dataclass(frozen=True)
class PostgreSQLDeliveryJournal:
    inbox: InboxRepository
    jobs: JobRepository
    artifacts: PostgreSQLArtifactStore
    history: PostgreSQLHistory

    def contains(self, root: str, key: str) -> bool:
        return self.inbox.contains(root, key)

    def count(self, root: str) -> int:
        return self.jobs.assignment_count(root)

    def authorize(self, job: Job, files: list[str]) -> None:
        for result_id in files:
            self.artifacts.get(job, result_id)

    def append(self, job: Job, mail: OutgoingMail, text: str) -> int | None:
        return self.inbox.append(job, mail.dest, mail.source, text, mail.operation_key)

    def schedule(self, job: Job, dest: str, seq: int, payload: dict) -> Job:
        if files := payload.get("attachments"):
            self.artifacts.bind_mail(seq, files)
        return self.jobs.insert(job.conversation_id, "inbox", job.root_job_id, actor=dest, inbox_seq=seq, payload=payload)

    def record(self, job: Job, kind: str, content: str, **options) -> None:
        self.history.record(job, kind, content, **options)

    def mark_delivered(self, job: Job) -> None:
        self.jobs.mark_effect(job)
