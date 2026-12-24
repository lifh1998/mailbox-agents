"""同一事务中的任务行读写及跨进程角色租约。"""

import json
from time import time
from uuid import uuid4

from core.contracts.jobs import Job, JobConflict
from core.features.session.ports import SessionJobWindow

from ..database import TERMINAL_SQL, Connection
from ..mailbox.roles import RoleRepository

LEASE_SECONDS = 15
_JOB_COLUMNS = ", ".join(name for name in Job.__dataclass_fields__ if name != "identity")
_ACTOR_AVAILABLE = """NOT EXISTS (
    SELECT 1 FROM jobs AS actor WHERE actor.actor_session_key = jobs.actor_session_key
    AND (actor.status IN ('running', 'waiting_user_input', 'waiting_assistance')
         OR (jobs.kind != 'decision' AND actor.status = 'waiting_approval')
         OR (actor.status = 'queued' AND actor.resume_kind IS NOT NULL AND actor.job_id != jobs.job_id))
)"""


class JobRepository:
    def __init__(self, db: Connection, owner: str, roles: RoleRepository):
        self._db = db
        self._owner = owner
        self._roles = roles

    def select(self, where: str, args: tuple = (), order: str = "ordinal") -> list[Job]:
        return [
            Job(**dict(row), identity=self._roles.identity(row["conversation_id"], row["actor_session_key"]))
            for row in self._db.execute(f"SELECT {_JOB_COLUMNS} FROM jobs WHERE {where} ORDER BY {order}", args)
        ]

    def get_job(self, job_id: str) -> Job | None:
        return next(iter(self.select("job_id = %s", (job_id,))), None)

    def roots_by_id(self, conversation: str, ids: tuple[str, ...]) -> list[Job]:
        return self.select(
            "conversation_id = %s AND kind = 'root' AND job_id = ANY(%s)", (conversation, list(ids)), "ordinal DESC",
        )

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
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (job_id, root or job_id, conversation, actor, kind, status, uuid4().hex,
             json.dumps(payload or {}, ensure_ascii=False), request_id, inbox_seq, reply_id),
        )
        return self.get_job(job_id)

    def active_root(self, conversation: str) -> Job | None:
        """旧库可能积压多个根任务。先恢复占用角色的断点，再按受理顺序排空。"""
        row = self._db.execute(
            f"""SELECT r.job_id FROM jobs r
               WHERE r.conversation_id = %s AND r.kind = 'root'
               AND r.status NOT IN {TERMINAL_SQL}
               ORDER BY EXISTS (SELECT 1 FROM jobs j WHERE j.root_job_id = r.job_id
                                AND j.kind != 'root' AND j.status = 'running') DESC,
                        EXISTS (SELECT 1 FROM jobs j WHERE j.root_job_id = r.job_id
                                AND j.status IN ('waiting_approval','waiting_user_input','waiting_assistance')) DESC,
                        r.ordinal LIMIT 1""", (conversation,),
        ).fetchone()
        return self.get_job(row["job_id"]) if row else None

    def claim(self, job_id: str, retryable: bool) -> Job | None:
        candidate = self.get_job(job_id)
        if candidate is None or not (active := self.active_root(candidate.conversation_id)):
            return None
        if active.job_id != candidate.root_job_id:
            return None
        cursor = self._db.execute(
            f"""UPDATE jobs SET status = 'running', attempts = attempts + 1, retryable = %s,
                  owner_id = %s, lease_until = %s
               WHERE job_id = %s AND kind != 'root' AND status = 'queued' AND cancel_requested = FALSE
               AND EXISTS (SELECT 1 FROM jobs AS root WHERE root.job_id = jobs.root_job_id
                           AND root.cancel_requested = FALSE)
               AND {_ACTOR_AVAILABLE}""",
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
            """UPDATE jobs SET lease_until = %s WHERE job_id = %s AND owner_id = %s AND attempts = %s AND turn_id = %s
               AND status = 'running' AND cancel_requested = FALSE AND lease_until > %s""",
            (now + LEASE_SECONDS, job.job_id, job.owner_id, job.attempts, job.turn_id, now),
        ).rowcount == 1

    def release(self) -> None:
        self._db.execute(
            "UPDATE jobs SET lease_until = 0 WHERE owner_id = %s AND status = 'running'", (self._owner,),
        )

    def request_job(self, conversation: str, kind: str, request_id: str | None) -> Job | None:
        if request_id is None:
            return None
        return next(iter(self.select(
            "conversation_id = %s AND kind = %s AND request_id = %s", (conversation, kind, request_id)
        )), None)

    def decision_job(self, conversation: str, reply_id: str) -> Job | None:
        return next(iter(self.select(
            "conversation_id = %s AND kind = 'decision' AND reply_id = %s", (conversation, reply_id)
        )), None)

    def waiting_job(self, conversation: str, reply_id: str) -> Job | None:
        return next(iter(self.select(
            "conversation_id = %s AND status = 'waiting_approval' AND reply_id = %s",
            (conversation, reply_id),
        )), None)

    def pending_jobs(self) -> list[Job]:
        return self.select("kind != 'root' AND status = 'queued'")

    def pending_page(self, after: int, limit: int) -> tuple[list[Job], int]:
        # 不用 OFFSET。领取、取消或合并回信都会令上一页的记录从队列中消失。
        rows = self._db.execute(
            f"""SELECT ordinal, {_JOB_COLUMNS} FROM jobs
                WHERE ordinal > %s AND kind != 'root' AND status = 'queued' AND NOT cancel_requested
                  AND actor_session_key IS NOT NULL AND {_ACTOR_AVAILABLE}
                ORDER BY ordinal LIMIT %s""", (after, limit),
        )
        jobs = []
        cursor = 0
        for row in rows:
            cursor = row.pop("ordinal")
            identity = self._roles.identity(row["conversation_id"], row["actor_session_key"])
            jobs.append(Job(**row, identity=identity))
        return jobs, cursor if len(jobs) == limit else 0

    def children(self, job: Job) -> list[Job]:
        return self.select("root_job_id = %s AND kind != 'root'", (job.root_job_id,))

    def assignment_count(self, root_id: str) -> int:
        return self._db.execute(
            """SELECT COUNT(*) AS total FROM jobs WHERE root_job_id = %s
               AND kind = 'inbox' AND actor_session_key != conversation_id""",
            (root_id,),
        ).fetchone()["total"]

    def session_jobs(self, conversation: str, *, roots: bool = False) -> list[Job]:
        kind = "=" if roots else "!="
        return self.select(f"conversation_id = %s AND kind {kind} 'root'", (conversation,), "ordinal DESC")

    def session_window(self, conversation: str, *, recent_limit: int) -> SessionJobWindow:
        if recent_limit < 0:
            raise ValueError("近期任务数量不能为负数。")
        active = self.select(
            f"conversation_id = %s AND status NOT IN {TERMINAL_SQL}", (conversation,), "ordinal DESC",
        )
        ongoing = tuple(item for item in active if item.kind == "root")
        work = tuple(item for item in active if item.kind != "root")
        recent = tuple(self.select(
            f"conversation_id = %s AND kind = 'root' AND status IN {TERMINAL_SQL}",
            (conversation, recent_limit), "ordinal DESC LIMIT %s",
        ))
        ids = tuple(root.job_id for root in ongoing + recent)
        return SessionJobWindow(ongoing, recent, work, self._delegated_roots(ids))

    def _delegated_roots(self, root_ids: tuple[str, ...]) -> frozenset[str]:
        if not root_ids:
            return frozenset()
        rows = self._db.execute(
            """SELECT DISTINCT root_job_id FROM jobs WHERE root_job_id = ANY(%s)
                AND kind = 'inbox' AND actor_session_key != conversation_id""",
            (list(root_ids),),
        )
        return frozenset(row["root_job_id"] for row in rows)

    def legacy_response(self, conversation: str, kind: str, reply_id: str, call_id: str | None) -> Job | None:
        return next(iter(self.select(
            """conversation_id = %s AND kind = %s AND reply_id = %s
               AND (kind != 'answer' OR input_json::json ->> 'tool_call_id' = %s)""",
            (conversation, kind, reply_id, call_id),
        )), None)

    def mark_effect(self, job: Job) -> None:
        self._db.execute("UPDATE jobs SET effect_committed = TRUE WHERE job_id = %s", (job.job_id,))

    def choose_mode(self, job: Job, mode: str) -> None:
        if job.kind != "message" or mode not in {"plan", "react"}:
            raise ValueError("只能在任务开始时确定执行模式。")
        changed = self._db.execute(
            """UPDATE jobs SET input_json = jsonb_set(input_json::jsonb, '{mode}', to_jsonb(%s::text))::text
               WHERE job_id = %s AND input_json::json ->> 'mode' = 'auto'""",
            (mode, job.root_job_id),
        )
        if not changed.rowcount:
            raise JobConflict("任务执行模式已经确定。")

    def settle(self, job: Job, status: str, detail: str | None, reply_id: str | None) -> None:
        self._db.execute(
            """UPDATE jobs SET status = %s, last_error = %s, reply_id = COALESCE(%s, reply_id),
                   owner_id = NULL, lease_until = NULL WHERE job_id = %s""",
            (status, detail, reply_id, job.job_id),
        )

    def settle_legacy_approval(self, job: Job, status: str) -> None:
        self._db.execute(
            """UPDATE jobs SET status = %s WHERE root_job_id = %s AND actor_session_key = %s
               AND status = 'waiting_approval' AND reply_id = %s""",
            (status, job.root_job_id, job.actor_session_key, job.reply_id),
        )

    def update_root(self, root_id: str, status: str, detail: str | None) -> None:
        self._db.execute("UPDATE jobs SET status = %s, last_error = %s WHERE job_id = %s", (status, detail, root_id))

    def has_active_job(self, actor: str) -> bool:
        return self._db.execute(
            """SELECT 1 FROM jobs WHERE actor_session_key = %s
               AND status IN ('queued', 'running', 'waiting_approval', 'waiting_user_input', 'waiting_assistance')
               LIMIT 1""",
            (actor,),
        ).fetchone() is not None

    def request_cancel(self, job: Job) -> None:
        clause = "root_job_id = %s" if job.kind == "root" else "job_id = %s"
        self._db.execute(
            f"""UPDATE jobs SET cancel_requested = TRUE,
                status = CASE WHEN status IN ('queued', 'waiting_approval', 'waiting_user_input', 'waiting_assistance')
                                   AND kind != 'root'
                              THEN 'cancelled' ELSE status END
                WHERE {clause} AND status NOT IN ('succeeded', 'failed', 'interrupted', 'cancelled')""",
            (job.job_id,),
        )

    def cancel_legacy_pair(self, job: Job, parked: Job) -> None:
        if job.kind == "decision":
            self._db.execute(
                "UPDATE jobs SET status = 'cancelled', cancel_requested = TRUE WHERE job_id = %s",
                (parked.job_id,),
            )
        elif job.kind != "root":
            self._db.execute(
                """UPDATE jobs SET cancel_requested = TRUE,
                   status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END
                   WHERE root_job_id = %s AND kind = 'decision' AND reply_id = %s
                   AND actor_session_key = %s AND status IN ('queued', 'running')""",
                (job.root_job_id, parked.reply_id, parked.actor_session_key),
            )

    def cancel_children(self, root_id: str) -> None:
        self._db.execute(
            """UPDATE jobs SET cancel_requested = TRUE,
                      status = CASE WHEN status = 'running' THEN status ELSE 'cancelled' END
               WHERE root_job_id = %s AND kind != 'root' AND status IN
                   ('running', 'queued', 'waiting_approval', 'waiting_user_input', 'waiting_assistance')""", (root_id,),
        )

    def due_conversations(self, cutoff: float) -> list[str]:
        rows = self._db.execute(
            """SELECT conversation_id FROM jobs WHERE kind != 'root' AND status = 'running'
                   AND (lease_until IS NULL OR lease_until <= %s)
               UNION
               SELECT j.conversation_id FROM assistance_requests a JOIN jobs j ON a.helper_job_id = j.job_id
               WHERE a.status = 'waiting' AND a.deadline <= %s AND j.status IN ('running', 'queued')""",
            (cutoff, cutoff),
        )
        return [row["conversation_id"] for row in rows]

    def expired(self, conversation: str, cutoff: float) -> list[Job]:
        return self.select(
            """conversation_id = %s AND kind != 'root' AND status = 'running'
               AND (lease_until IS NULL OR lease_until <= %s)""", (conversation, cutoff),
        )

    def requeue(self, job: Job) -> None:
        self._db.execute(
            "UPDATE jobs SET status = 'queued', owner_id = NULL, lease_until = NULL WHERE job_id = %s",
            (job.job_id,),
        )

    def retryable(self, job: Job) -> bool:
        return bool(self._db.execute("SELECT retryable FROM jobs WHERE job_id = %s", (job.job_id,)).fetchone()["retryable"])
