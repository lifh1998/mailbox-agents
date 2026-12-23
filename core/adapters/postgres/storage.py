"""在单个 PostgreSQL 事务内协调任务、角色快照、计划、回信与日志。"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from time import time
from typing import Unpack
from uuid import uuid4

from agentscope.message import HintBlock
from agentscope.state import AgentState

from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.base import BaseJobStorage
from core.domain.artifacts import (
    DEFAULT_INLINE_BYTES,
    DEFAULT_MAX_BYTES,
    DEFAULT_READ_LIMIT,
    DEFAULT_TTL_SECONDS,
    ArtifactError,
    ArtifactQuota,
    attachment_note,
    validate_attachments,
)
from core.domain.assistance import AssistanceRequest, AssistanceResult, CommunicationPolicy
from core.domain.coordination import DelegationPolicy
from core.domain.identity import MEMBER_SEP, MemberIdentity, member_key
from core.domain.interactions import InteractionKind, Pause
from core.domain.jobs import Job, JobConflict
from core.domain.outcomes import MemberReport, Resolution, Target
from core.domain.plan import Plan
from core.domain.tracing import TraceOptions, job_span
from core.ports.artifacts import ArtifactBackend
from core.ports.session import SessionJobWindow
from core.schemas import AssistanceView

from .admission import JobAdmission
from .artifacts import PostgreSQLArtifactStore
from .assistance import AssistanceRepository
from .database import Connection, PostgreSQLDatabase
from .history import PostgreSQLHistory
from .inbox import InboxRepository
from .interactions import InteractionRepository
from .jobs import JobRepository
from .lifecycle import JobLifecycle
from .memory import PostgreSQLMemoryStore
from .plans import PlanRepository
from .roles import RoleRepository
from .states import StateRepository


class PostgreSQLStorage(BaseJobStorage):
    def __init__(
        self, dsn: str, *, schema: str = "mailbox", artifact_backend: ArtifactBackend | None = None,
        artifact_ttl: float = DEFAULT_TTL_SECONDS,
        artifact_max_bytes: int = DEFAULT_MAX_BYTES, artifact_inline_bytes: int = DEFAULT_INLINE_BYTES,
        artifact_read_limit: int = DEFAULT_READ_LIMIT,
        artifact_quota: ArtifactQuota = ArtifactQuota(),
    ) -> None:
        super().__init__()
        self.schema = schema
        self._database = PostgreSQLDatabase(dsn, schema)
        self._db = self._database.connection
        try:
            with self.transaction():
                self._roles = RoleRepository(self._database)
                self._jobs = JobRepository(self._db, self._owner, self._roles)
                self._inbox = InboxRepository(self._db)
                self.interactions = InteractionRepository(self._db)
                self.plans = PlanRepository(self._db, self._roles)
                self.history = PostgreSQLHistory(self._db)
                self.memories = PostgreSQLMemoryStore(self._database, self._require_running)
                if artifact_backend is None:
                    artifact_backend = LocalArtifactBackend(self._database.artifact_directory)
                self.artifacts = PostgreSQLArtifactStore(
                    self._database, artifact_backend, self._require_running, ttl=artifact_ttl,
                    max_bytes=artifact_max_bytes, inline_bytes=artifact_inline_bytes, read_limit=artifact_read_limit,
                    quota=artifact_quota,
                )
                self._states = StateRepository(self._db, self._roles)
                self._assistance = AssistanceRepository(
                    self._db, self._jobs, self._roles, self.plans, self.history, self.artifacts,
                )
                self._lifecycle = JobLifecycle(
                    self._jobs, self._states, self.interactions, self.plans, self.history, self.memories.queue,
                    self._assistance, self.memories.history,
                )
                self._admission = JobAdmission(
                    self._jobs, self._states, self.interactions, self.history, self._lifecycle,
                )
                self._lifecycle.cleanup_legacy()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._database.close()

    def bind_roles(self, members: tuple[MemberIdentity, ...]) -> None:
        self._roles.bind(members)

    def member_address(self, name: str) -> str:
        return self._roles.address(name)

    def member_display(self, name: str) -> str:
        return self._roles.display(name)

    def assistance_policy(self, job: Job, policy: CommunicationPolicy) -> CommunicationPolicy:
        with self.read_snapshot():
            return self._assistance.policy_for(job, policy)

    def assistance_available(self, job: Job, policy: CommunicationPolicy, *, target: str | None = None) -> bool:
        with self.read_snapshot():
            return self._assistance.available(job, policy, target=target)

    def park_assistance(
        self, job: Job, state: AgentState, pause: Pause, request: AssistanceRequest, policy: CommunicationPolicy,
    ) -> bool:
        with self.transaction():
            current = self._owned(job)
            if not current:
                return False
            if self._cancelled(current):
                self._finish(current, "cancelled")
                return True
            self._assistance.park(current, state, pause, request, policy)
            self._save_checkpoint(current, state)
            self._lifecycle.refresh_root(current.root_job_id)
            return True

    def finish_assistance(self, job: Job, result: AssistanceResult, state: AgentState | None = None) -> bool:
        with self.transaction():
            current = self._owned(job)
            if not current or not current.is_assistance:
                return False
            if self._cancelled(current):
                self._finish(current, "cancelled")
                return True
            if state is not None:
                if state.session_id != current.actor_session_key:
                    raise JobConflict("协助状态不属于当前工作项。")
                self.history.capture(current, state)
            self._lifecycle.finish(current, "succeeded", assistance_result=result)
            return True

    def assistance_result(self, job: Job) -> tuple[Pause, AssistanceResult]:
        return self._assistance.result(job)

    def assistance_for(self, conversation: str, root_ids: tuple[str, ...]) -> dict[str, list[AssistanceView]]:
        return self._assistance.progress(conversation, root_ids)

    def read_snapshot(self) -> AbstractContextManager[None]:
        return self._database.read_snapshot()

    def transaction(self) -> AbstractContextManager[None]:
        return self._database.transaction()

    def load(self, session_id: str) -> AgentState:
        return self._states.load(session_id)

    def save(self, state: AgentState) -> None:
        with self.transaction():
            self._write_state(state)

    def _write_state(self, state: AgentState) -> None:
        self._states.save(state)

    def begin_external(self, job: Job) -> bool:
        with self.transaction():
            self._require_running(job)
            return self.interactions.begin_external(job)

    @contextmanager
    def _local_effect(self, job: Job | None) -> Iterator[None]:
        """执行权、本轮批准、实际变更与完成标记共用事务。"""
        with self.transaction():
            if job is not None:
                self._require_running(job)
                if job.resume_kind == "approval":
                    self.interactions.commit_local(job)
            yield
            if job is not None:
                self._jobs.mark_effect(job)

    def commit_effect(self, job: Job | None, write: Callable[[Connection], None]) -> None:
        with self._local_effect(job):
            write(self._db)

    def commit_approval(self, job: Job, expected: Pause, apply: Callable[[], str]) -> str:
        with self._local_effect(job):
            interaction = self.interactions.by_turn(job.turn_id)
            if (job.resume_kind != "approval" or not interaction or interaction.job_id != job.job_id
                    or interaction.pause != expected):
                raise JobConflict("操作与当前审批不匹配。")
            output = apply()
            self.interactions.save_output(job, output)
            return output

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get_job(job_id)

    def request_job(self, conversation: str, kind: str, request_id: str | None) -> Job | None:
        return self._jobs.request_job(conversation, kind, request_id)

    def decision_job(self, conversation: str, reply_id: str) -> Job | None:
        return self._jobs.decision_job(conversation, reply_id)

    def previous_response(self, conversation: str, kind: InteractionKind, reply_id: str,
                          call_id: str | None, request_id: str | None, payload: dict) -> Job | None:
        return self._admission.previous_response(conversation, kind, reply_id, call_id, request_id, payload)

    def waiting_job(self, conversation: str, reply_id: str) -> Job | None:
        return self._jobs.waiting_job(conversation, reply_id)

    def pending_jobs(self) -> list[Job]:
        return self._jobs.pending_jobs()

    def children(self, job: Job) -> list[Job]:
        return self._jobs.children(job)

    def session_jobs(self, conversation: str, *, roots: bool = False) -> list[Job]:
        return self._jobs.session_jobs(conversation, roots=roots)

    def session_window(self, conversation: str, *, recent_limit: int) -> SessionJobWindow:
        with self.read_snapshot():
            return self._jobs.session_window(conversation, recent_limit=recent_limit)

    def active_root(self, conversation: str) -> Job | None:
        return self._jobs.active_root(conversation)

    def enqueue_message(self, conversation: str, text: str, request_id: str | None, mode: str = "react") -> Job:
        with self.transaction():
            return self._admission.enqueue_message(conversation, text, request_id, mode)

    def choose_mode(self, job: Job, mode: str) -> None:
        with self.transaction():
            self._require_running(job)
            self._jobs.choose_mode(job, mode)
            self.history.record(job, "mode", mode)

    def record_model_call(self, job: Job, stage: str, detail: str) -> None:
        with self.transaction():
            self._require_running(job)
            self.history.record(job, "model_call", detail, name=stage, key=f"model:{uuid4().hex}")

    def record_trace(self, job: Job, kind: str, content: str, **options: Unpack[TraceOptions]) -> None:
        """调度等待、审批说明和执行期观察分别核对队列状态、断点或租约。"""
        with self.transaction():
            current = self.get_job(job.job_id)
            if not current or (current.root_job_id, current.turn_id) != (job.root_job_id, job.turn_id):
                return
            if kind == "mail_wait":
                if current.status != "queued" or self.history.contains(current.root_job_id, options["key"]):
                    return
            elif current.status == "waiting_approval":
                if current.attempts != job.attempts or kind not in {"model_start", "model_call", "approval_summary"}:
                    return
            elif not self._owned(job):
                return
            self.history.record(current, kind, content, **options)

    def save_execution_plan(self, job: Job, plan: Plan, leader: str) -> None:
        """汇总与计划快照一同入库，避免最后一封回信处理完后任务提前成功。"""
        with self.transaction():
            self._require_running(job)
            for step in plan.steps:
                if step.status == "pending" and step.attachments:
                    self.artifacts.protect_sources(job, tuple(step.attachments))
            self.plans.save(job.root_job_id, plan)
            self.history.record(job, "plan", plan.model_dump_json(), name=plan.phase, actor=leader)
            if plan.phase == "summarizing":
                self._jobs.insert(job.conversation_id, "summary", job.root_job_id, actor=job.conversation_id)

    def enqueue_answer(self, parked: Job, payload: dict, request_id: str | None) -> Job:
        with self.transaction():
            return self._admission.resume(parked, "clarification", payload["tool_call_id"], payload, request_id)

    def enqueue_decision(
        self, conversation: str, reply_id: str, approved: bool, request_id: str | None, *,
        tool_call_id: str | None = None,
    ) -> Job:
        with self.transaction():
            return self._admission.enqueue_decision(
                conversation, reply_id, approved, request_id, tool_call_id=tool_call_id,
            )

    def claim_job(self, job_id: str, *, retryable: bool = True) -> Job | None:
        with self.transaction():
            job = self._jobs.claim(job_id, retryable)
            if job:
                self.history.started(job)
                self._lifecycle.refresh_root(job.root_job_id)
            return job

    def renew_job(self, job: Job) -> bool:
        with self.transaction():
            return self._jobs.renew(job)

    def release_claims(self) -> None:
        with self.transaction():
            self._jobs.release()

    @staticmethod
    def _local_recipient(conversation: str, dest: str) -> bool:
        if dest == conversation:
            return True
        # 会话 ID 可以以单个冒号结尾，按已知会话构造前缀，避免从第一个 :: 错拆。
        prefix = member_key(conversation, "")
        if not dest.startswith(prefix):
            return False
        role = dest[len(prefix):]
        return bool(role) and MEMBER_SEP not in role

    def send_mail(
        self, job: Job, dest: str, source: str, hint: str, operation_key: str, *, final_delivery: bool = False,
        step_id: str | None = None, report_kind: str = "result", target: Target | None = None,
        targets: list[Target] | None = None,
        report: MemberReport | None = None, resolution: Resolution | None = None,
        assignment_no: int | None = None, review_required: bool = False, query_key: str | None = None,
        attachments: list[str] | None = None,
    ) -> bool:
        with self.transaction():
            if self._require_running(job).is_assistance:
                raise JobConflict("协助不能向其他角色派发工作或代替正式分工回信。")
            if recipient := self._roles.identity(job.conversation_id, dest):
                dest = member_key(job.conversation_id, recipient.address)
            files = validate_attachments(attachments)
            if files:
                if not self._local_recipient(job.conversation_id, dest):
                    raise ArtifactError("结果附件只能在同一会话内转交。")
                for result_id in files:
                    self.artifacts.get(job, result_id)
            # 幂等检查、根任务计数和投信共用写事务。Plan 自己限制步骤数、补充轮次和版本。
            if dest != job.conversation_id and self.get_job(job.root_job_id).payload.get("mode") != "plan":
                if self._inbox.contains(job.root_job_id, operation_key):
                    return False
                DelegationPolicy.require_capacity(self._jobs.assignment_count(job.root_job_id))
            seq = self._inbox.append(job, dest, source, hint + attachment_note(files), operation_key)
            if seq is None:
                return False
            payload = {"step_id": step_id} if step_id else {}
            if files:
                self.artifacts.bind_mail(seq, files)
                payload["attachments"] = files
            if final_delivery:
                kind = report.status if report else report_kind
                if job.payload.get("approved") is False:
                    kind = "rejected"
                    resolution = None
                payload.update(source_job_id=job.job_id, report_kind=kind, step_id=job.payload.get("step_id"),
                               reported_at=time())
                if report:
                    payload["report"] = report.model_dump()
                if resolution:
                    payload["resolution"] = resolution.model_dump()
            else:
                if targets:
                    payload["targets"] = targets
                if target:
                    payload["target"] = target
                if assignment_no is not None:
                    payload["assignment_no"] = assignment_no
                if review_required:
                    payload["review_required"] = True
                if query_key:
                    payload["query_key"] = query_key
            delivery = self._jobs.insert(
                job.conversation_id, "inbox", job.root_job_id, actor=dest, inbox_seq=seq, payload=payload,
            )
            self.history.record(
                job, "report" if final_delivery else "assignment", report.render() if report else hint, actor=source,
                name=delivery.member_name or "Leader", key=f"mail:{operation_key}", step_id=step_id,
                status=report.status if report else None, links=[job_span(delivery.job_id)], attributes={"mail_seq": seq},
            )
            if final_delivery:
                if resolution:
                    self.history.record(
                        job, "resolve", hint, actor="Leader", name=resolution.call_id,
                        key=f"resolve:{operation_key}",
                    )
                self._jobs.mark_effect(job)
            return True

    def has_delivery(self, job: Job, operation_key: str) -> bool:
        return self._inbox.has_delivery(job, operation_key)

    def _mail_sequences(self, job: Job) -> tuple[int, ...]:
        # 专家按分工收信，Plan 一封回信对应一次状态转换。
        if job.is_member or self.get_job(job.root_job_id).payload.get("mode") == "plan":
            return (job.inbox_seq,) if job.inbox_seq is not None else ()
        return self._inbox.ready_replies(job, self.children(job))

    def unread_mail(self, job: Job) -> list[tuple[int, HintBlock]]:
        return self._inbox.unread_mail(job, self._mail_sequences(job))

    def received_mail(self, job: Job) -> list[HintBlock]:
        if job.is_member and job.kind == "decision":
            # 审批续接沿用原分工，不能按角色取最新信件，后续分工可能已经排队。
            parked = self.waiting_job(job.conversation_id, job.reply_id)
            if not parked or parked.actor_session_key != job.actor_session_key or parked.root_job_id != job.root_job_id:
                return []
            job = parked
        return self._inbox.received_mail(job)

    def member_dialogue(self, job: Job) -> list[tuple[HintBlock, HintBlock]]:
        return self._inbox.member_dialogue(job)

    def bind_input(self, job: Job, state: AgentState, mail_ids: list[int]) -> None:
        with self.transaction():
            self._require_running(job)
            if mail_ids and not set(mail_ids).issubset(self._mail_sequences(job)):
                raise JobConflict("只能确认当前执行项允许接收且已就绪的信件。")
            # 先确认专家交付。即使随后推理失败或进程重启，也保留该步骤的证据。
            payload = job.payload
            if mail_ids and payload.get("step_id") and (kind := payload.get("report_kind")):
                if job.actor_session_key != job.conversation_id or mail_ids != [job.inbox_seq]:
                    raise JobConflict("当前执行项与步骤回信不匹配。")
                proof = Resolution.model_validate(payload["resolution"]) if "resolution" in payload else None
                self.plans.receive(
                    job.root_job_id, job.inbox_seq, payload["step_id"], kind, proof,
                    attachments=payload.get("attachments"),
                )
            self._write_state(state)
            self._inbox.acknowledge(job, mail_ids)
            if mail_ids:
                self.history.received(job, mail_ids)

    def _save_checkpoint(self, job: Job, state: AgentState) -> None:
        self._write_state(state)
        self.history.capture(job, state)

    def _finish(self, job: Job, status: str, state: AgentState | None = None, detail: str | None = None) -> None:
        if state is not None:
            self._save_checkpoint(job, state)
        self._lifecycle.finish(job, status, state, detail)

    def cancel_job(self, job: Job) -> None:
        with self.transaction():
            self._lifecycle.cancel(job)

    def recover_jobs(self, *, now: float | None = None) -> list[Job]:
        with self.transaction():
            recovered = self._lifecycle.recover(now=now)
            self._inbox.adopt_legacy_mail(self._jobs)
            return recovered
