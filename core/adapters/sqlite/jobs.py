"""同一事务中的任务行读写及跨进程角色租约。"""

import json
import sqlite3
from time import time
from uuid import uuid4

from core.domain.jobs import Job, JobConflict
from core.ports.session import SessionJobWindow

from .database import TERMINAL_SQL
from .roles import RoleRepository

LEASE_SECONDS = 15
_JOB_COLUMNS = ", ".join(name for name in Job.__dataclass_fields__ if name != "identity")


class JobRepository:
    def __init__(self, db: sqlite3.Connection, owner: str, roles: RoleRepository):
        self._db = db
        self._owner = owner
        self._roles = roles

    def select(self, where: str, args: tuple = (), order: str = "rowid") -> list[Job]:
        return [
            Job(**dict(row), identity=self._roles.identity(row["conversation_id"], row["actor_session_key"]))
            for row in self._db.execute(f"SELECT {_JOB_COLUMNS} FROM jobs WHERE {where} ORDER BY {order}", args)
        ]

    def get_job(self, job_id: str) -> Job | None:
        return next(iter(self.select("job_id = ?", (job_id,))), None)

    def insert(
        self, conversation: str, kind: str, root: str | None = None, *,
        actor: str | None = None, payload: dict | None = None,
        request_id: str | None = None, inbox_seq: int | None = None,
        reply_id: str | None = None, status: str = "queued",
    ) -> Job:
        job_id = uuid4().hex
        self._db.execute(
            """INSERT INTO jobs (job_id, root_job_id, conversation_id, actor_session_key, kind,
               status, turn_id, input_json, request_id, inbox_seq, reply_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, root or job_id, conversation, actor, kind, status, uuid4().hex,
             json.dumps(payload or {}, ensure_ascii=False), request_id, inbox_seq, reply_id),
        )
        return self.get_job(job_id)

    def active_root(self, conversation: str) -> Job | None:
        """旧库可能积压多个根任务。先恢复占用角色的断点，再按受理顺序排空。"""
        row = self._db.execute(
            f"""SELECT r.job_id FROM jobs r
               WHERE r.conversation_id = ? AND r.kind = 'root'
               AND r.status NOT IN {TERMINAL_SQL}
               ORDER BY EXISTS (SELECT 1 FROM jobs j WHERE j.root_job_id = r.job_id
                                AND j.kind != 'root' AND j.status = 'running') DESC,
                        EXISTS (SELECT 1 FROM jobs j WHERE j.root_job_id = r.job_id
                                AND j.status IN ('waiting_approval','waiting_user_input')) DESC,
                        r.rowid LIMIT 1""", (conversation,),
        ).fetchone()
        return self.get_job(row[0]) if row else None

    def claim(self, job_id: str, retryable: bool) -> Job | None:
        candidate = self.get_job(job_id)
        if candidate is None or not (active := self.active_root(candidate.conversation_id)):
            return None
        if active.job_id != candidate.root_job_id:
            return None
        cursor = self._db.execute(
            """UPDATE jobs SET status = 'running', attempts = attempts + 1, retryable = ?,
                  owner_id = ?, lease_until = ?
               WHERE job_id = ? AND kind != 'root' AND status = 'queued' AND cancel_requested = 0
               AND EXISTS (SELECT 1 FROM jobs AS root WHERE root.job_id = jobs.root_job_id
                           AND root.cancel_requested = 0)
               AND NOT EXISTS (SELECT 1 FROM jobs AS actor
                               WHERE actor.actor_session_key = jobs.actor_session_key
                               AND (actor.status = 'running'
                                    OR actor.status = 'waiting_user_input'
                                    OR (jobs.kind != 'decision' AND actor.status = 'waiting_approval')
                                    OR (actor.status = 'queued' AND actor.resume_kind IS NOT NULL
                                        AND actor.job_id != jobs.job_id)))""",
            (retryable, self._owner, time() + LEASE_SECONDS, job_id),
        )
        if cursor.rowcount != 1:
            return None
        return self.get_job(job_id)

    def renew(self, job: Job) -> bool:
        if job.owner_id != self._owner:
            return False
        now = time()
        return self._db.execute(
            """UPDATE jobs SET lease_until = ? WHERE job_id = ? AND owner_id = ? AND attempts = ? AND turn_id = ?
               AND status = 'running' AND cancel_requested = 0 AND lease_until > ?""",
            (now + LEASE_SECONDS, job.job_id, job.owner_id, job.attempts, job.turn_id, now),
        ).rowcount == 1

    def release(self) -> None:
        self._db.execute(
            "UPDATE jobs SET lease_until = 0 WHERE owner_id = ? AND status = 'running'", (self._owner,),
        )

    def request_job(self, conversation: str, kind: str, request_id: str | None) -> Job | None:
        if request_id is None:
            return None
        return next(iter(self.select(
            "conversation_id = ? AND kind = ? AND request_id = ?", (conversation, kind, request_id)
        )), None)

    def decision_job(self, conversation: str, reply_id: str) -> Job | None:
        return next(iter(self.select(
            "conversation_id = ? AND kind = 'decision' AND reply_id = ?", (conversation, reply_id)
        )), None)

    def waiting_job(self, conversation: str, reply_id: str) -> Job | None:
        return next(iter(self.select(
            "conversation_id = ? AND status = 'waiting_approval' AND reply_id = ?",
            (conversation, reply_id),
        )), None)

    def pending_jobs(self) -> list[Job]:
        return self.select("kind != 'root' AND status = 'queued'")

    def children(self, job: Job) -> list[Job]:
        return self.select("root_job_id = ? AND kind != 'root'", (job.root_job_id,))

    def assignment_count(self, root_id: str) -> int:
        return self._db.execute(
            "SELECT COUNT(*) FROM jobs WHERE root_job_id = ? AND kind = 'inbox' AND actor_session_key != conversation_id",
            (root_id,),
        ).fetchone()[0]

    def session_jobs(self, conversation: str, *, roots: bool = False) -> list[Job]:
        kind = "=" if roots else "!="
        return self.select(f"conversation_id = ? AND kind {kind} 'root'", (conversation,), "rowid DESC")

    def session_window(self, conversation: str, *, recent_limit: int) -> SessionJobWindow:
        if recent_limit < 0:
            raise ValueError("近期任务数量不能为负数。")
        active = self.select(
            f"conversation_id = ? AND status NOT IN {TERMINAL_SQL}", (conversation,), "rowid DESC",
        )
        ongoing = tuple(item for item in active if item.kind == "root")
        work = tuple(item for item in active if item.kind != "root")
        recent = tuple(self.select(
            f"conversation_id = ? AND kind = 'root' AND status IN {TERMINAL_SQL}",
            (conversation, recent_limit), "rowid DESC LIMIT ?",
        ))
        ids = tuple(root.job_id for root in ongoing + recent)
        return SessionJobWindow(ongoing, recent, work, self._delegated_roots(ids))

    def _delegated_roots(self, root_ids: tuple[str, ...]) -> frozenset[str]:
        if not root_ids:
            return frozenset()
        slots = ",".join("?" for _ in root_ids)
        rows = self._db.execute(
            f"""SELECT DISTINCT root_job_id FROM jobs WHERE root_job_id IN ({slots})
                AND kind = 'inbox' AND actor_session_key != conversation_id""",
            root_ids,
        )
        return frozenset(row[0] for row in rows)

    def legacy_response(self, conversation: str, kind: str, reply_id: str, call_id: str | None) -> Job | None:
        return next(iter(self.select(
            """conversation_id = ? AND kind = ? AND reply_id = ?
               AND (kind != 'answer' OR json_extract(input_json, '$.tool_call_id') = ?)""",
            (conversation, kind, reply_id, call_id),
        )), None)

    def mark_effect(self, job: Job) -> None:
        self._db.execute("UPDATE jobs SET effect_committed = 1 WHERE job_id = ?", (job.job_id,))

    def choose_mode(self, job: Job, mode: str) -> None:
        if job.kind != "message" or mode not in {"plan", "react"}:
            raise ValueError("只能在任务开始时确定执行模式。")
        changed = self._db.execute(
            """UPDATE jobs SET input_json = json_set(input_json, '$.mode', ?)
               WHERE job_id = ? AND json_extract(input_json, '$.mode') = 'auto'""",
            (mode, job.root_job_id),
        )
        if not changed.rowcount:
            raise JobConflict("任务执行模式已经确定。")

    def settle(self, job: Job, status: str, detail: str | None, reply_id: str | None) -> None:
        self._db.execute(
            """UPDATE jobs SET status = ?, last_error = ?, reply_id = COALESCE(?, reply_id),
                   owner_id = NULL, lease_until = NULL WHERE job_id = ?""",
            (status, detail, reply_id, job.job_id),
        )

    def settle_legacy_approval(self, job: Job, status: str) -> None:
        self._db.execute(
            """UPDATE jobs SET status = ? WHERE root_job_id = ? AND actor_session_key = ?
               AND status = 'waiting_approval' AND reply_id = ?""",
            (status, job.root_job_id, job.actor_session_key, job.reply_id),
        )

    def update_root(self, root_id: str, status: str, detail: str | None) -> None:
        self._db.execute("UPDATE jobs SET status = ?, last_error = ? WHERE job_id = ?", (status, detail, root_id))

    def has_active_job(self, actor: str) -> bool:
        return self._db.execute(
            """SELECT 1 FROM jobs WHERE actor_session_key = ?
               AND status IN ('queued', 'running', 'waiting_approval', 'waiting_user_input') LIMIT 1""",
            (actor,),
        ).fetchone() is not None

    def request_cancel(self, job: Job) -> None:
        clause = "root_job_id = ?" if job.kind == "root" else "job_id = ?"
        self._db.execute(
            f"""UPDATE jobs SET cancel_requested = 1,
                status = CASE WHEN status IN ('queued', 'waiting_approval', 'waiting_user_input') AND kind != 'root'
                              THEN 'cancelled' ELSE status END
                WHERE {clause} AND status NOT IN ('succeeded', 'failed', 'interrupted', 'cancelled')""",
            (job.job_id,),
        )

    def cancel_legacy_pair(self, job: Job, parked: Job) -> None:
        if job.kind == "decision":
            self._db.execute(
                "UPDATE jobs SET status = 'cancelled', cancel_requested = 1 WHERE job_id = ?",
                (parked.job_id,),
            )
        elif job.kind != "root":
            self._db.execute(
                """UPDATE jobs SET cancel_requested = 1,
                   status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END
                   WHERE root_job_id = ? AND kind = 'decision' AND reply_id = ?
                   AND actor_session_key = ? AND status IN ('queued', 'running')""",
                (job.root_job_id, parked.reply_id, parked.actor_session_key),
            )

    def cancel_children(self, root_id: str) -> None:
        self._db.execute(
            """UPDATE jobs SET cancel_requested = 1,
                      status = CASE WHEN status = 'running' THEN status ELSE 'cancelled' END
               WHERE root_job_id = ? AND kind != 'root' AND status IN
                   ('running', 'queued', 'waiting_approval', 'waiting_user_input')""", (root_id,),
        )

    def expired(self, cutoff: float) -> list[Job]:
        return self.select(
            "kind != 'root' AND status = 'running' AND (lease_until IS NULL OR lease_until <= ?)", (cutoff,),
        )

    def requeue(self, job: Job) -> None:
        self._db.execute(
            "UPDATE jobs SET status = 'queued', owner_id = NULL, lease_until = NULL WHERE job_id = ?",
            (job.job_id,),
        )

    def retryable(self, job: Job) -> bool:
        return bool(self._db.execute("SELECT retryable FROM jobs WHERE job_id = ?", (job.job_id,)).fetchone()[0])
