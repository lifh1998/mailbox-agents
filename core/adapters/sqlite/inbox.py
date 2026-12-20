"""信件唯一投递、查询与同一事务中的回执确认。"""

import sqlite3

from agentscope.message import HintBlock

from core.domain.identity import parse_key
from core.domain.jobs import Job, JobConflict

from .jobs import JobRepository

INBOX_DRAIN_LIMIT = 100


class InboxRepository:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def append(self, job: Job, dest: str, source: str, hint: str, operation_key: str) -> int | None:
        cursor = self._db.execute(
            """INSERT INTO inbox (dest, payload, root_job_id, source_job_id, operation_key)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT(root_job_id, operation_key) DO NOTHING""",
            (dest, HintBlock(source=source, hint=hint).model_dump_json(),
             job.root_job_id, job.job_id, operation_key),
        )
        return cursor.lastrowid if cursor.rowcount == 1 else None

    def has_delivery(self, job: Job, operation_key: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM inbox WHERE root_job_id = ? AND operation_key = ? AND source_job_id = ?",
            (job.root_job_id, operation_key, job.job_id),
        ).fetchone() is not None

    def contains(self, root_id: str, operation_key: str) -> bool:
        """同一根任务内的操作键唯一。不同于 has_delivery，这里不要求来自同一执行项。"""
        return self._db.execute(
            "SELECT 1 FROM inbox WHERE root_job_id = ? AND operation_key = ?", (root_id, operation_key),
        ).fetchone() is not None

    @staticmethod
    def ready_replies(job: Job, family: list[Job]) -> tuple[int, ...]:
        # 已领用的本封信按调度配置执行。合并的其余每一封都须单独检查来源。
        return tuple(
            item.inbox_seq for item in family
            if item.inbox_seq is not None and item.actor_session_key == job.actor_session_key
            and not item.input_bound and item.status in {"queued", "running"}
            and ((item.job_id == job.job_id and item.status == "running") or item.reply_ready(family))
        )

    def unread_mail(self, job: Job, sequences: tuple[int, ...]) -> list[tuple[int, HintBlock]]:
        if not sequences:
            return []
        slots = ",".join("?" for _ in sequences)
        rows = self._db.execute(
            f"""SELECT inbox.seq, inbox.payload FROM inbox JOIN jobs ON jobs.inbox_seq = inbox.seq
               WHERE dest = ? AND inbox.root_job_id = ? AND acked = 0
               AND inbox.seq IN ({slots})
               AND jobs.status IN ('queued', 'running') ORDER BY inbox.seq LIMIT ?""",
            (job.actor_session_key, job.root_job_id, *sequences, INBOX_DRAIN_LIMIT),
        )
        return [(row[0], HintBlock.model_validate_json(row[1])) for row in rows]

    def received_mail(self, job: Job) -> list[HintBlock]:
        # Leader 汇总本轮全部回信。专家每个执行项只接收自己绑定的那一封分工。
        query = "SELECT payload FROM inbox WHERE dest = ? AND root_job_id = ? AND acked = 1"
        args = (job.actor_session_key, job.root_job_id)
        if job.is_member:
            query += " AND seq = ?"
            args += (job.inbox_seq,)
        return [HintBlock.model_validate_json(row[0]) for row in self._db.execute(query + " ORDER BY seq", args)]

    def member_dialogue(self, job: Job) -> list[tuple[HintBlock, HintBlock]]:
        if not job.is_member:
            return []
        # 审批后的回信由 decision 发出，沿原 reply_id 找回分工，不能用最新一封来信代替。
        rows = self._db.execute(
            """SELECT request.payload, reply.payload FROM jobs AS sender
               JOIN inbox AS reply ON reply.source_job_id = sender.job_id AND reply.dest = sender.conversation_id
               JOIN jobs AS original ON original.actor_session_key = sender.actor_session_key
                   AND original.root_job_id = sender.root_job_id AND original.kind = 'inbox'
                   AND (original.job_id = sender.job_id OR
                       (sender.kind = 'decision' AND original.reply_id = sender.reply_id))
               JOIN inbox AS request ON request.seq = original.inbox_seq AND request.acked = 1
               JOIN jobs AS root ON root.job_id = sender.root_job_id
               WHERE sender.actor_session_key = ? AND sender.conversation_id = ? AND sender.status = 'succeeded'
                   AND (root.status = 'succeeded' OR root.job_id = ?) AND reply.operation_key LIKE 'report:%'
               ORDER BY reply.seq""",
            (job.actor_session_key, job.conversation_id, job.root_job_id),
        )
        return [(HintBlock.model_validate_json(row[0]), HintBlock.model_validate_json(row[1])) for row in rows]

    def acknowledge(self, job: Job, mail_ids: list[int]) -> None:
        self._db.execute("UPDATE jobs SET input_bound = 1 WHERE job_id = ?", (job.job_id,))
        if not mail_ids:
            return
        changed = self._db.executemany(
            "UPDATE inbox SET acked = 1 WHERE seq = ? AND dest = ? AND root_job_id = ? AND acked = 0",
            [(seq, job.actor_session_key, job.root_job_id) for seq in mail_ids],
        )
        if changed.rowcount != len(mail_ids):
            raise JobConflict("信件已确认或不属于当前分工。")
        # 合并到同一轮的信件由当前执行项负责结算。
        self._db.executemany(
            "UPDATE jobs SET status = 'succeeded', input_bound = 1 WHERE inbox_seq = ? AND status = 'queued'",
            [(seq,) for seq in mail_ids],
        )

    def adopt_legacy_mail(self, jobs: JobRepository) -> None:
        roots = {}
        for seq, dest in self._db.execute("SELECT seq, dest FROM inbox WHERE root_job_id IS NULL"):
            conversation, _ = parse_key(dest)
            if conversation not in roots:
                roots[conversation] = jobs.insert(conversation, "root", payload={"legacy": True})
            root = roots[conversation]
            self._db.execute("UPDATE inbox SET root_job_id = ? WHERE seq = ?", (root.job_id, seq))
            jobs.insert(conversation, "inbox", root.job_id, actor=dest, inbox_seq=seq)
