"""同一写事务中结算执行项，处理取消、租约失效和根任务状态联动。"""

from dataclasses import dataclass
from time import time

from core.contracts.checkpoints import Checkpoint
from core.contracts.interactions import WAITING
from core.contracts.jobs import TERMINAL, Job, JobConflict
from core.contracts.tracing import tool_span
from core.features.assistance.models import AssistanceResult

from ..mailbox.assistance import AssistanceRepository
from ..mailbox.plans import PlanRepository
from ..memory.extraction_queue import MemoryQueue
from ..memory.history import PostgreSQLMemoryHistory
from .history import PostgreSQLHistory
from .interactions import InteractionRepository
from .jobs import JobRepository
from .states import StateRepository


@dataclass(frozen=True)
class JobLifecycle:
    """只操作已绑定到同一连接的仓库，不新建事务或调用外部服务。"""

    jobs: JobRepository
    states: StateRepository
    interactions: InteractionRepository
    plans: PlanRepository
    history: PostgreSQLHistory
    extractions: MemoryQueue
    assistance: AssistanceRepository
    past_answers: PostgreSQLMemoryHistory

    def cleanup_legacy(self) -> None:
        # 旧版本可能已经结算任务，但快照里仍留着待审批调用。
        for job in self.jobs.select("kind = 'decision' AND status IN ('failed', 'interrupted', 'cancelled')"):
            self._close_interaction(job)

    def finish(
        self, job: Job, status: str, state: Checkpoint | None = None, detail: str | None = None,
        *, assistance_result: AssistanceResult | None = None,
    ) -> None:
        if job.is_assistance:
            if status not in TERMINAL:
                raise JobConflict("只读协助不能再次等待工具审批或协助。")
            if status == "cancelled":
                assistance_result = AssistanceResult(status="failed", content="协助已取消。")
            elif job.payload["deadline"] <= time():
                assistance_result = AssistanceResult(status="failed", content="协助已超时。")
            elif not assistance_result:
                assistance_result = AssistanceResult(status="failed", content="未取得协助结果。")
            if assistance_result.status == "failed":
                status = "failed" if status == "succeeded" else status
                detail = assistance_result.content
            self.assistance.report_to_requester(job, assistance_result)
        self.history.record(job, "status", detail or status, name=status, status=status,
                            duration_ms=self.history.elapsed(job))
        waiting = status in WAITING.values()
        if waiting:
            kind = "approval" if status == WAITING["approval"] else "clarification"
            pause = self.states.checkpoints.read_pause(state, kind)
            self.interactions.park(job, pause)
            self.history.record(
                job, "pause", "等待用户审批" if kind == "approval" else "等待用户补充信息",
                name=pause.name, status=status, links=[tool_span(pause.reply_id, pause.tool_call_id)],
            )
        elif status in {"cancelled", "failed", "interrupted"} and job.resuming:
            self._close_interaction(job)
        if job.kind == "decision":
            if status == "waiting_user_input":
                self.jobs.settle_legacy_approval(job, "succeeded")
            elif status in TERMINAL:
                self._close_interaction(job)
                self.jobs.settle_legacy_approval(job, status)
        self.jobs.settle(job, status, detail, state.reply_id if waiting else None)
        self.refresh_root(job.root_job_id, leader_state=state if not job.is_member else None)
        if job.is_member and not self.jobs.has_active_job(job.actor_session_key):
            self.states.release_member(job.actor_session_key, state)

    def _close_interaction(self, job: Job) -> None:
        if job.status == "waiting_assistance":
            self.assistance.cancel_wait(job)
        self.interactions.cancel(job.job_id)
        self.states.interrupt(job)

    def cancel(self, job: Job) -> None:
        current = self.jobs.get_job(job.job_id)
        if current is None or current.status in TERMINAL:
            return
        self.history.record(job, "cancel", "请求停止", actor="用户")
        parked = [
            item for item in self.jobs.children(job)
            if (item.status in {"waiting_approval", "waiting_user_input", "waiting_assistance"}
                or (item.resuming and item.status == "queued")) and (
                job.kind == "root" or item.job_id == job.job_id
                or (job.kind == "decision" and item.reply_id == job.reply_id
                    and item.actor_session_key == job.actor_session_key)
            )
        ]
        self.jobs.request_cancel(job)
        if current.is_assistance and current.status == "queued":
            self.finish(current, "cancelled")
            return
        for item in parked:
            self._close_interaction(item)
            self.jobs.cancel_legacy_pair(job, item)
        self.refresh_root(job.root_job_id)

    def _interrupt_plan(self, root_id: str, children: list[Job]) -> None:
        """不可恢复的某步失败后，撤销未执行分工，阻止并行专家继续提交。"""
        plan = self.plans.get(root_id)
        if plan and plan.phase != "interrupted":
            plan.interrupt()
            self.plans.save(root_id, plan)
        for item in children:
            if item.status in {"waiting_approval", "waiting_user_input", "waiting_assistance"} or (
                item.resuming and item.status not in TERMINAL
            ):
                self._close_interaction(item)
        self.jobs.cancel_children(root_id)

    def refresh_root(self, root_id: str, *, leader_state: Checkpoint | None = None) -> None:
        root = self.jobs.get_job(root_id)
        children = self.jobs.children(root)
        if root.should_interrupt_plan(children):
            self._interrupt_plan(root_id, children)
            children = self.jobs.children(root)
        status = root.aggregate_status(children)
        detail = next((job.last_error for job in reversed(children) if job.last_error and not job.is_assistance), None)
        if root.payload.get("mode") == "plan" and status == "succeeded":
            plan = self.plans.get(root_id)
            if not plan or plan.phase != "completed":
                status, detail = "interrupted", "计划没有完成汇总，已停止以避免重复执行。"
                self._interrupt_plan(root_id, children)
        self.jobs.update_root(root_id, status, detail)
        if status in TERMINAL and root.status not in TERMINAL:
            self.history.record(root, "finish", detail or status, name=status, status=status,
                                duration_ms=self.history.elapsed(root))
            if status == "succeeded":
                self.extractions.enqueue(root)
                self.past_answers.project(root.job_id, leader_state)

    def recover(self, conversation: str, cutoff: float) -> list[Job]:
        recovered = []
        # 等待期包含排队和进程中断。截止时间优先于仍然有效的工作租约。
        for helper in self.assistance.expired(conversation, cutoff):
            self.jobs.request_cancel(helper)
            self.finish(helper, "failed", assistance_result=AssistanceResult(status="failed", content="协助已超时。"))
            recovered.append(self.jobs.get_job(helper.job_id))
        for expired in self.jobs.expired(conversation, cutoff):
            # 处理前一个超时项时可能已经撤销同组的其他分工。
            job = self.jobs.get_job(expired.job_id)
            root = self.jobs.get_job(job.root_job_id)
            self.history.record(job, "recovery", "执行租约失效，检查能否恢复。")
            if job.cancel_requested or root.cancel_requested:
                self.finish(job, "cancelled")
            elif job.can_resume(self.jobs.retryable(job) or (
                job.kind == "inbox" and job.is_member
                and self.states.checkpoints.has_delivery_draft(self.states.load(job.actor_session_key), job)
            )):
                self.jobs.requeue(job)
                self.refresh_root(job.root_job_id)
            else:
                self.finish(job, "interrupted", detail="上次执行中断，无法安全自动重试。")
            recovered.append(self.jobs.get_job(job.job_id))
        return recovered
