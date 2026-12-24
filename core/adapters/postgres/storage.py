"""在单个 PostgreSQL 事务内协调任务、角色快照、计划、回信与日志。"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from time import time
from typing import TypeVar, Unpack
from uuid import uuid4

from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.base import BaseJobStorage
from core.adapters.checkpoints import default_checkpoints
from core.contracts.checkpoints import Checkpoint, Checkpoints, Letter
from core.contracts.identity import MEMBER_SEP, MemberIdentity, member_key
from core.contracts.interactions import InteractionKind, Pause
from core.contracts.jobs import Job, JobConflict
from core.contracts.outcomes import MemberReport, Resolution, Target
from core.contracts.sessions import AssistanceView, MessagePage
from core.contracts.tools import MEMORY_WRITE_TOOLS
from core.contracts.tracing import TraceOptions
from core.features.assistance.models import AssistanceRequest, AssistanceResult, CommunicationPolicy
from core.features.mailbox import MailboxDelivery, OutgoingMail
from core.features.orchestration.models import Plan
from core.features.session.ports import SessionJobWindow
from core.features.workspace.models import (
    DEFAULT_INLINE_BYTES,
    DEFAULT_MAX_BYTES,
    DEFAULT_READ_LIMIT,
    DEFAULT_TTL_SECONDS,
    ArtifactQuota,
)
from core.features.workspace.ports import ArtifactBackend

from .database import PostgreSQLDatabase, RawConnection
from .execution.admission import JobAdmission
from .execution.history import PostgreSQLHistory
from .execution.interactions import InteractionRepository
from .execution.jobs import JobRepository
from .execution.lifecycle import JobLifecycle
from .execution.states import StateRepository
from .mailbox.assistance import AssistanceRepository
from .mailbox.delivery import PostgreSQLDeliveryJournal
from .mailbox.inbox import InboxRepository
from .mailbox.plans import PlanRepository
from .mailbox.roles import RoleRepository
from .memory.store import PostgreSQLMemoryStore
from .workspace.store import PostgreSQLArtifactStore

T = TypeVar("T")


class PostgreSQLStorage(BaseJobStorage):
    def __init__(
        self, dsn: str, *, schema: str = "mailbox", artifact_backend: ArtifactBackend | None = None,
        artifact_ttl: float = DEFAULT_TTL_SECONDS,
        artifact_max_bytes: int = DEFAULT_MAX_BYTES, artifact_inline_bytes: int = DEFAULT_INLINE_BYTES,
        artifact_read_limit: int = DEFAULT_READ_LIMIT,
        artifact_quota: ArtifactQuota = ArtifactQuota(),
        pool_size: int = 8,
        checkpoints: Checkpoints | None = None,
    ) -> None:
        super().__init__()
        if checkpoints is None:
            checkpoints = default_checkpoints()
        self._checkpoints = checkpoints
        self.schema = schema
        self._database = PostgreSQLDatabase(dsn, schema, pool_size=pool_size)
        self._db = self._database.connection
        try:
            with self.transaction():
                self._roles = RoleRepository(self._database)
                self._jobs = JobRepository(self._db, self._owner, self._roles)
                self._inbox = InboxRepository(self._db, checkpoints)
                self.interactions = InteractionRepository(self._db)
                self.plans = PlanRepository(self._db, self._roles, checkpoints)
                self.history = PostgreSQLHistory(self._db)
                self.memories = PostgreSQLMemoryStore(self._database, self._require_running, checkpoints)
                if artifact_backend is None:
                    artifact_backend = LocalArtifactBackend(self._database.artifact_directory)
                self.artifacts = PostgreSQLArtifactStore(
                    self._database, artifact_backend, self._require_running, ttl=artifact_ttl,
                    max_bytes=artifact_max_bytes, inline_bytes=artifact_inline_bytes, read_limit=artifact_read_limit,
                    quota=artifact_quota,
                )
                self._delivery = MailboxDelivery(
                    PostgreSQLDeliveryJournal(self._inbox, self._jobs, self.artifacts, self.history),
                )
                self._states = StateRepository(self._db, self._roles, checkpoints)
                self._assistance = AssistanceRepository(
                    self._db, self._jobs, self._roles, self.plans, self.history, self.artifacts, checkpoints,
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

    def healthcheck(self) -> bool:
        return self._database.healthcheck()

    async def run_sync(self, work: Callable[[], T]) -> T:
        return await self._database.run_sync(work)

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
        self, job: Job, state: Checkpoint, pause: Pause, request: AssistanceRequest, policy: CommunicationPolicy,
    ) -> bool:
        with self.conversation_transaction(job.conversation_id):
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

    def finish_assistance(self, job: Job, result: AssistanceResult, state: Checkpoint | None = None) -> bool:
        with self.conversation_transaction(job.conversation_id):
            current = self._owned(job)
            if not current or not current.is_assistance:
                return False
            if self._cancelled(current):
                self._finish(current, "cancelled")
                return True
            if state is not None:
                if state.session_id != current.actor_session_key:
                    raise JobConflict("协助状态不属于当前工作项。")
                self.history.capture(current, self._checkpoints.events(state, current.root_job_id))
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

    def conversation_transaction(self, conversation: str) -> AbstractContextManager[None]:
        return self._database.transaction(conversation)

    def load(self, session_id: str) -> Checkpoint:
        return self._states.load(session_id)

    def load_pending(self, session_id: str) -> Checkpoint:
        return self._states.load_pending(session_id)

    def prepare_messages(self, session_id: str) -> None:
        if self._database.in_transaction or MEMBER_SEP in session_id:
            return
        if self._states.needs_projection(session_id):
            with self.conversation_transaction(session_id):
                self._states.project_legacy(session_id)

    def message_page(self, session_id: str, *, before: int | None, limit: int) -> MessagePage | None:
        return self._states.message_page(session_id, before=before, limit=limit)

    def roots_by_id(self, conversation: str, ids: tuple[str, ...]) -> list[Job]:
        return self._jobs.roots_by_id(conversation, ids)

    def save(self, state: Checkpoint) -> None:
        # 旧脚本可能直接保存含成员后缀的角色键，不能把它当作会话键。
        conversation = None if MEMBER_SEP in state.session_id else state.session_id
        with self._database.transaction(conversation):
            self._write_state(state)

    def _write_state(self, state: Checkpoint) -> None:
        self._states.save(state)

    def begin_external(self, job: Job) -> bool:
        with self.conversation_transaction(job.conversation_id):
            self._require_running(job)
            return self.interactions.begin_external(job)

    @contextmanager
    def _local_effect(self, job: Job | None) -> Iterator[None]:
        """执行权、本轮批准、实际变更与完成标记共用事务。"""
        with self._database.transaction(job.conversation_id if job else None):
            if job is not None:
                self._require_running(job)
                if job.resume_kind == "approval":
                    self.interactions.commit_local(job)
            yield
            if job is not None:
                self._jobs.mark_effect(job)

    def commit_effect(self, job: Job | None, write: Callable[[RawConnection], None]) -> None:
        # 调用方提供的任意 SQL 无法从 Job 推断冲突范围，保留旧式排他事务。
        with self.transaction(), self._local_effect(job):
            write(self._db.current)

    def commit_approval(self, job: Job, expected: Pause, apply: Callable[[], str]) -> str:
        with self._local_effect(job):
            interaction = self.interactions.by_turn(job.turn_id)
            if (job.resume_kind != "approval" or not interaction or interaction.job_id != job.job_id
                    or interaction.pause != expected):
                raise JobConflict("操作与当前审批不匹配。")
            # 预览复核与实际写入之间也不能有其他会话修改同一份记忆。
            if expected.name in MEMORY_WRITE_TOOLS:
                self._database.lock_resource("memory")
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

    def pending_page(self, after: int, limit: int) -> tuple[list[Job], int]:
        return self._jobs.pending_page(after, limit)

    def try_conversation(self, conversation: str) -> AbstractContextManager[bool]:
        return self._database.try_conversation(conversation)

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
        with self.conversation_transaction(conversation):
            return self._admission.enqueue_message(conversation, text, request_id, mode)

    def choose_mode(self, job: Job, mode: str) -> None:
        with self.conversation_transaction(job.conversation_id):
            self._require_running(job)
            self._jobs.choose_mode(job, mode)
            self.history.record(job, "mode", mode)

    def record_model_call(self, job: Job, stage: str, detail: str) -> None:
        with self.conversation_transaction(job.conversation_id):
            self._require_running(job)
            self.history.record(job, "model_call", detail, name=stage, key=f"model:{uuid4().hex}")

    def record_trace(self, job: Job, kind: str, content: str, **options: Unpack[TraceOptions]) -> None:
        """调度等待、审批说明和执行期观察分别核对队列状态、断点或租约。"""
        with self.conversation_transaction(job.conversation_id):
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
        with self.conversation_transaction(job.conversation_id):
            self._require_running(job)
            for step in plan.steps:
                if step.status == "pending" and step.attachments:
                    self.artifacts.protect_sources(job, tuple(step.attachments))
            self.plans.save(job.root_job_id, plan)
            self.history.record(job, "plan", plan.model_dump_json(), name=plan.phase, actor=leader)
            if plan.phase == "summarizing":
                self._jobs.insert(job.conversation_id, "summary", job.root_job_id, actor=job.conversation_id)

    def enqueue_answer(self, parked: Job, payload: dict, request_id: str | None) -> Job:
        with self.conversation_transaction(parked.conversation_id):
            return self._admission.resume(parked, "clarification", payload["tool_call_id"], payload, request_id)

    def enqueue_decision(
        self, conversation: str, reply_id: str, approved: bool, request_id: str | None, *,
        tool_call_id: str | None = None,
    ) -> Job:
        with self.conversation_transaction(conversation):
            return self._admission.enqueue_decision(
                conversation, reply_id, approved, request_id, tool_call_id=tool_call_id,
            )

    def claim_job(self, job_id: str, *, retryable: bool = True) -> Job | None:
        candidate = self.get_job(job_id)
        if candidate is None:
            return None
        with self.conversation_transaction(candidate.conversation_id):
            job = self._jobs.claim(job_id, retryable)
            if job:
                self.history.started(job)
                self._lifecycle.refresh_root(job.root_job_id)
            return job

    def renew_job(self, job: Job) -> bool:
        with self.conversation_transaction(job.conversation_id):
            return self._jobs.renew(job)

    def release_claims(self) -> None:
        with self.transaction():
            self._jobs.release()

    def send_mail(
        self, job: Job, dest: str, source: str, hint: str, operation_key: str, *, final_delivery: bool = False,
        step_id: str | None = None, report_kind: str = "result", target: Target | None = None,
        targets: list[Target] | None = None,
        report: MemberReport | None = None, resolution: Resolution | None = None,
        assignment_no: int | None = None, review_required: bool = False, query_key: str | None = None,
        attachments: list[str] | None = None,
    ) -> bool:
        """兼容旧签名，事务内的投递策略由通用信箱执行。"""
        with self.conversation_transaction(job.conversation_id):
            self._require_running(job)
            if recipient := self._roles.identity(job.conversation_id, dest):
                dest = member_key(job.conversation_id, recipient.address)
            if attachments:
                self._database.lock_resource("artifacts")
            mail = OutgoingMail(
                dest, source, hint, operation_key, final_delivery=final_delivery, step_id=step_id,
                report_kind=report_kind, target=target, targets=targets, report=report, resolution=resolution,
                assignment_no=assignment_no, review_required=review_required, query_key=query_key,
                attachments=attachments,
            )
            root = self._jobs.get_job(job.root_job_id)
            return self._delivery.deliver(job, mail, mode=root.payload.get("mode", "react"))

    def has_delivery(self, job: Job, operation_key: str) -> bool:
        return self._inbox.has_delivery(job, operation_key)

    def _mail_sequences(self, job: Job) -> tuple[int, ...]:
        # 专家按分工收信，Plan 一封回信对应一次状态转换。
        if job.is_member or self.get_job(job.root_job_id).payload.get("mode") == "plan":
            return (job.inbox_seq,) if job.inbox_seq is not None else ()
        return self._inbox.ready_replies(job, self.children(job))

    def unread_mail(self, job: Job) -> list[tuple[int, Letter]]:
        return self._inbox.unread_mail(job, self._mail_sequences(job))

    def received_mail(self, job: Job) -> list[Letter]:
        if job.is_member and job.kind == "decision":
            # 审批续接沿用原分工，不能按角色取最新信件，后续分工可能已经排队。
            parked = self.waiting_job(job.conversation_id, job.reply_id)
            if not parked or parked.actor_session_key != job.actor_session_key or parked.root_job_id != job.root_job_id:
                return []
            job = parked
        return self._inbox.received_mail(job)

    def member_dialogue(self, job: Job) -> list[tuple[Letter, Letter]]:
        return self._inbox.member_dialogue(job)

    def bind_input(self, job: Job, state: Checkpoint, mail_ids: list[int]) -> None:
        with self.conversation_transaction(job.conversation_id):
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
            self._inbox.acknowledge(job, mail_ids)
            self._write_state(state)
            if mail_ids:
                self.history.received(job, mail_ids)

    def _save_checkpoint(self, job: Job, state: Checkpoint) -> None:
        self._write_state(state)
        self.history.capture(job, self._checkpoints.events(state, job.root_job_id))

    def _finish(self, job: Job, status: str, state: Checkpoint | None = None, detail: str | None = None) -> None:
        if state is not None:
            self._save_checkpoint(job, state)
        self._lifecycle.finish(job, status, state, detail)

    def cancel_job(self, job: Job) -> None:
        with self.conversation_transaction(job.conversation_id):
            self._lifecycle.cancel(job)

    def recover_jobs(self, *, now: float | None = None) -> list[Job]:
        cutoff = time() if now is None else now
        recovered = []
        # 仅锁定到期项所属会话。持锁后重新检查，避免覆盖稍早成功的续租或结算。
        for conversation in self._jobs.due_conversations(cutoff):
            with self.try_conversation(conversation) as acquired:
                if acquired:
                    recovered.extend(self._lifecycle.recover(conversation, cutoff))
        if self._db.execute("SELECT 1 FROM inbox WHERE root_job_id IS NULL LIMIT 1").fetchone():
            with self.transaction():
                self._inbox.adopt_legacy_mail(self._jobs)
        return recovered
