"""协助请求与正式分工分开保存。所有状态转换都由调用方的短写事务保护。"""

from collections.abc import Iterator
from dataclasses import dataclass
from time import time
from uuid import uuid4

from agentscope.state import AgentState
from psycopg.rows import DictRow

from core.agents.state import read_pause
from core.domain.artifacts import ArtifactError
from core.domain.assistance import ASSIST_TOOL, AssistanceRequest, AssistanceResult, CommunicationPolicy, would_cycle
from core.domain.interactions import Pause
from core.domain.jobs import Job, JobConflict
from core.domain.plan import FINISHED
from core.domain.tracing import job_span, tool_span
from core.ports.artifacts import ArtifactStore
from core.schemas import AssistanceView

from .database import Connection
from .history import PostgreSQLHistory
from .jobs import JobRepository
from .plans import PlanRepository
from .roles import RoleRepository


@dataclass(frozen=True)
class _Route:
    helper_id: str | None = None
    deadline: float | None = None
    result: AssistanceResult | None = None
    reused: bool = False

    @classmethod
    def blocked(cls, reason: str) -> "_Route":
        return cls(result=AssistanceResult(status="blocked", content=reason))


class AssistanceRepository:
    def __init__(
        self, db: Connection, jobs: JobRepository, roles: RoleRepository, plans: PlanRepository,
        history: PostgreSQLHistory, artifacts: ArtifactStore,
    ) -> None:
        self._db = db
        self._jobs = jobs
        self._roles = roles
        self._plans = plans
        self._history = history
        self._artifacts = artifacts
        db.execute("""
            CREATE TABLE IF NOT EXISTS assistance_requests (
                root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                requester_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                requester_role_id TEXT NOT NULL,
                target_role_id TEXT NOT NULL,
                reply_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                arguments TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                paused_turn_id TEXT PRIMARY KEY,
                helper_job_id TEXT REFERENCES jobs(job_id),
                deadline DOUBLE PRECISION,
                status TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting','resolved','cancelled')),
                resume_turn_id TEXT UNIQUE,
                result_json TEXT,
                UNIQUE (requester_job_id, reply_id, tool_call_id)
            );
            CREATE INDEX IF NOT EXISTS ix_assistance_root ON assistance_requests(root_job_id);
            CREATE INDEX IF NOT EXISTS ix_assistance_pending ON assistance_requests(helper_job_id)
                WHERE status = 'waiting';
            CREATE INDEX IF NOT EXISTS ix_assistance_deadline ON assistance_requests(deadline)
                WHERE status = 'waiting';
        """)

    def progress(self, conversation: str, root_ids: tuple[str, ...]) -> dict[str, list[AssistanceView]]:
        """以申请为单位投影，复用、拒绝和未创建临时工作项的结果仍可独立查看。"""
        if not root_ids:
            return {}
        rows = self._db.execute("""
            SELECT r.root_job_id, r.requester_job_id, sender.name AS requester, target.name AS helper,
                   parent.input_json::json ->> 'step_id' AS step_id,
                   parent.input_json::json ->> 'assignment_no' AS assignment_no,
                   COALESCE(event.kind = 'assistance_reuse', FALSE) AS reused,
                   CASE
                       WHEN r.status = 'cancelled' OR child.status = 'cancelled' THEN 'cancelled'
                       WHEN r.status = 'resolved' THEN r.result_json::json ->> 'status'
                       WHEN child.cancel_requested THEN 'cancelling'
                       ELSE child.status
                   END AS status
            FROM assistance_requests r
            JOIN jobs parent ON parent.job_id = r.requester_job_id AND parent.root_job_id = r.root_job_id
            LEFT JOIN execution_events event ON event.root_job_id = r.root_job_id
                 AND event.event_key = 'assist:' || r.paused_turn_id
            JOIN team_roles sender ON sender.role_id = r.requester_role_id
            LEFT JOIN team_roles target ON target.role_id = r.target_role_id
            LEFT JOIN jobs child ON child.job_id = r.helper_job_id AND child.root_job_id = r.root_job_id
            WHERE parent.conversation_id = %s AND r.root_job_id = ANY(%s)
            ORDER BY event.seq, r.paused_turn_id
        """, (conversation, list(root_ids)))
        result: dict[str, list[AssistanceView]] = {}
        for row in rows:
            root = row.pop("root_job_id")
            row["helper"] = row["helper"] or "未授权专家"
            result.setdefault(root, []).append(AssistanceView(**row))
        return result

    def available(self, job: Job, policy: CommunicationPolicy) -> bool:
        if job.kind != "inbox" or not job.is_member or not job.identity or not policy.targets_for(job.identity.role_id):
            return False
        # 即使请求被拒绝或复用，不允许由反复续接绕开单轮 SDK 的迭代上限。
        count = self._db.execute(
            "SELECT count(*) AS n FROM assistance_requests WHERE root_job_id=%s", (job.root_job_id,),
        ).fetchone()["n"]
        return count < 2 * policy.max_requests

    def _edges(self, root_id: str) -> Iterator[tuple[str, str]]:
        for edge in self._db.execute(
            "SELECT requester_role_id, target_role_id FROM assistance_requests "
            "WHERE root_job_id=%s AND status='waiting'", (root_id,),
        ):
            yield edge["requester_role_id"], edge["target_role_id"]
        plan = self._plans.get(root_id)
        if plan:
            # 尚未完成的正式步骤也可能等待当前申请方。按稳定身份合并等待图。
            pending = {s.id: self._roles.role_id(s.agent) for s in plan.steps if s.status not in FINISHED}
            for step in plan.steps:
                if step.id in pending:
                    for dependency in step.depends_on:
                        if dependency in pending:
                            yield pending[step.id], pending[dependency]

    def _route(self, job: Job, request: AssistanceRequest, policy: CommunicationPolicy) -> _Route:
        sender = job.identity.role_id
        target = self._roles.by_id(request.agent)
        if not target or request.agent == sender or not policy.permits(sender, request.agent):
            return _Route.blocked("当前分工无权请求该角色协助。")
        try:
            for result_id in request.attachments:
                self._artifacts.get(job, result_id)
        except ArtifactError:
            return _Route.blocked("协助所需附件已失效或未获授权。")

        # 命中仍需复核权限。相同正文但不同来源角色、根任务或附件不得复用。
        previous = self._db.execute("""
            SELECT helper_job_id, deadline, result_json FROM assistance_requests
            WHERE root_job_id=%s AND requester_role_id=%s AND target_role_id=%s AND fingerprint=%s
              AND deadline > %s AND (status='waiting' OR result_json::json ->> 'status'='completed')
            ORDER BY deadline DESC LIMIT 1
        """, (job.root_job_id, sender, request.agent, request.fingerprint(), time())).fetchone()
        if previous:
            raw = previous["result_json"]
            result = AssistanceResult.model_validate_json(raw) if raw else None
            return _Route(previous["helper_job_id"], previous["deadline"], result, reused=True)
        if would_cycle(sender, request.agent, self._edges(job.root_job_id)):
            return _Route.blocked("协助请求将形成循环等待，请向 Leader 说明依赖冲突。")
        total = self._db.execute(
            "SELECT count(*) AS n FROM jobs WHERE root_job_id=%s AND kind='assistance'", (job.root_job_id,),
        ).fetchone()["n"]
        if total >= policy.max_requests:
            return _Route.blocked("本次任务的协助次数已达上限。")
        if request.attachments:
            self._artifacts.protect_sources(job, tuple(request.attachments))
        deadline = time() + policy.timeout_seconds
        helper = self._jobs.insert(
            job.conversation_id, "assistance", job.root_job_id, actor=self._roles.helper_key(job.conversation_id, target),
            payload={
                "requester_job_id": job.job_id, "requester_role_id": sender, "target_role_id": request.agent,
                "objective": request.objective, "attachments": request.attachments,
                "step_id": job.payload.get("step_id"), "deadline": deadline,
            },
        )
        return _Route(helper.job_id, deadline)

    def park(
        self, job: Job, state: AgentState, pause: Pause, request: AssistanceRequest, policy: CommunicationPolicy,
    ) -> None:
        if (not job.is_member or job.kind != "inbox" or not job.identity or state.session_id != job.actor_session_key
                or pause.name != ASSIST_TOOL or pause != read_pause(state, "assistance")
                or request != AssistanceRequest.model_validate_json(pause.arguments)):
            raise JobConflict("协助申请与当前分工或工具断点不匹配。")
        if self._db.execute(
            "SELECT 1 FROM assistance_requests WHERE requester_job_id=%s AND reply_id=%s AND tool_call_id=%s",
            (job.job_id, pause.reply_id, pause.tool_call_id),
        ).fetchone():
            raise JobConflict("本次协助调用已提交。")
        route = self._route(job, request, policy) if self.available(job, policy) else _Route.blocked("协助不可用。")
        row = self._db.execute("""
            INSERT INTO assistance_requests(root_job_id, requester_job_id, requester_role_id, target_role_id,
                                            reply_id, tool_call_id, arguments, fingerprint, paused_turn_id,
                                            helper_job_id, deadline)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """, (job.root_job_id, job.job_id, job.identity.role_id, request.agent, pause.reply_id, pause.tool_call_id,
              pause.arguments, request.fingerprint(), job.turn_id, route.helper_id, route.deadline)).fetchone()
        target = self._roles.by_id(request.agent)
        links = [tool_span(pause.reply_id, pause.tool_call_id)]
        if route.helper_id:
            links.append(job_span(route.helper_id))
        self._history.record(
            job, "assistance_reuse" if route.reused else "assistance_request", request.objective,
            name=target.name if target else request.agent, key=f"assist:{job.turn_id}",
            links=links, attributes={"reused": route.reused},
        )
        if not route.result:
            self._history.record(
                job, "pause", "等待只读协助", name=pause.name, status="waiting_assistance",
                links=links, duration_ms=self._history.elapsed(job),
            )
        self._jobs.settle(job, "waiting_assistance", None, pause.reply_id)
        if route.result:
            self._answer(row, route.result)

    def _answer(self, row: DictRow, result: AssistanceResult) -> None:
        # 原调用与等待方的执行轮次必须仍然匹配。回复并重新排队在同一个事务里。
        turn_id = uuid4().hex
        changed = self._db.execute("""
            UPDATE jobs SET status='queued', resume_kind='assistance', turn_id=%s,
                            attempts=0, effect_committed=FALSE, last_error=NULL
            WHERE job_id=%s AND turn_id=%s AND status='waiting_assistance' AND NOT cancel_requested
        """, (turn_id, row["requester_job_id"], row["paused_turn_id"]))
        if changed.rowcount != 1:
            raise JobConflict("协助等待已失效。")
        self._db.execute("""
            UPDATE assistance_requests SET status='resolved', resume_turn_id=%s, result_json=%s
            WHERE paused_turn_id=%s AND status='waiting'
        """, (turn_id, result.model_dump_json(), row["paused_turn_id"]))
        requester = self._jobs.get_job(row["requester_job_id"])
        target = self._roles.by_id(row["target_role_id"])
        self._history.record(
            requester, "assistance_result", f"{result.status}\n{result.content}",
            name=target.name if target else row["target_role_id"], key=f"assist-result:{turn_id}",
            status=result.status, links=[job_span(row["helper_job_id"])] if row["helper_job_id"] else [],
        )

    def deliver(self, helper: Job, result: AssistanceResult) -> None:
        rows = self._db.execute(
            "SELECT * FROM assistance_requests WHERE helper_job_id=%s AND status='waiting'", (helper.job_id,),
        ).fetchall()
        for row in rows:
            self._answer(row, result)

    def result(self, job: Job) -> tuple[Pause, AssistanceResult]:
        row = self._db.execute("""
            SELECT reply_id, tool_call_id, arguments, result_json FROM assistance_requests
            WHERE requester_job_id=%s AND root_job_id=%s AND resume_turn_id=%s AND status='resolved'
        """, (job.job_id, job.root_job_id, job.turn_id)).fetchone()
        if not row or job.resume_kind != "assistance" or job.reply_id != row["reply_id"]:
            raise JobConflict("未找到本轮协助回执。")
        pause = Pause("assistance", row["reply_id"], row["tool_call_id"], ASSIST_TOOL, row["arguments"])
        return pause, AssistanceResult.model_validate_json(row["result_json"])

    def cancel_wait(self, requester: Job) -> None:
        rows = self._db.execute("""
            UPDATE assistance_requests SET status='cancelled' WHERE requester_job_id=%s AND status='waiting'
            RETURNING helper_job_id
        """, (requester.job_id,)).fetchall()
        for row in rows:
            helper_id = row["helper_job_id"]
            if not self._db.execute(
                "SELECT 1 FROM assistance_requests WHERE helper_job_id=%s AND status='waiting'", (helper_id,),
            ).fetchone():
                self._jobs.request_cancel(self._jobs.get_job(helper_id))

    def expired(self, cutoff: float) -> list[Job]:
        return self._jobs.select(
            "kind='assistance' AND status IN ('running','queued') AND job_id IN "
            "(SELECT helper_job_id FROM assistance_requests WHERE status='waiting' AND deadline <= %s)",
            (cutoff,),
        )
