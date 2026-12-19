"""只读查询和对外视图。使用相同的读事务构造会话、计划和交互状态。"""

from core.domain.identity import conversation_parts, public_actor_key
from core.domain.jobs import TERMINAL, Job
from core.ports.session import ConversationReader, SessionSnapshot, SnapshotReader
from core.schemas import ExecutionEvent, JobView, PendingApproval, SessionView


class SessionQueries:
    def __init__(self, store: ConversationReader, read_state: SnapshotReader) -> None:
        self.store = store
        self.read_state = read_state

    def snapshot(self, conversation: str) -> dict:
        return self.get_session(conversation).model_dump(mode="json")

    @staticmethod
    def _delegated_roots(jobs: list[Job]) -> set[str]:
        return {
            item.root_job_id for item in jobs
            if item.kind == "inbox" and item.is_member
        }

    def _plan_view(self, root: Job) -> dict | None:
        snapshot = self.store.plans.get(root.job_id)
        if snapshot is None:
            return None
        # 只投影公开字段，内部指令和回执不会自动进入快照。
        plan = snapshot.model_dump(include={
            "version": True, "phase": True,
            "steps": {"__all__": {
                "id", "title", "agent", "depends_on", "review_required",
                "status", "round", "question", "outcome",
            }},
        })
        if root.status not in TERMINAL:
            waiting = {
                child.payload.get("step_id") for child in self.store.children(root)
                if child.status == "waiting_approval"
                and not self.store.decision_job(child.conversation_id, child.reply_id)
            }
            for step in plan["steps"]:
                if step["id"] in waiting:
                    step["status"] = "waiting_approval"
        return plan

    def _job_view(self, job: Job, *, with_plan: bool = True) -> JobView:
        root = job if job.kind == "root" else self.store.get_job(job.root_job_id)
        payload = root.payload
        show_plan = with_plan and job.kind == "root" and payload.get("mode") == "plan"
        return JobView(
            job_id=job.job_id, root_job_id=job.root_job_id,
            status="cancelling" if job.cancel_requested and job.status == "running" else job.status,
            kind=job.kind,
            mode=payload.get("mode", "react"), requested_mode=payload.get("requested_mode", "react"),
            plan=self._plan_view(root) if show_plan else None,
            question=job.payload.get("text"), attempts=job.attempts, last_error=job.last_error,
            actor_session_key=public_actor_key(job.actor_session_key),
        )

    def list_jobs(self, conversation: str) -> list[JobView]:
        return [self._job_view(job, with_plan=False) for job in self.store.session_jobs(conversation, roots=True)]

    def job_events(
        self, conversation: str, root_id: str, after: int = 0, limit: int = 100,
    ) -> list[ExecutionEvent] | None:
        job = self.store.get_job(root_id)
        if not job or job.kind != "root" or job.conversation_id != conversation:
            return None
        return self.store.history.events(root_id, after, limit)

    def get_job(self, conversation: str, job_id: str) -> JobView | None:
        with self.store.read_snapshot():
            return self._get_job(conversation, job_id)

    def _get_job(self, conversation: str, job_id: str) -> JobView | None:
        job = self.store.get_job(job_id)
        if job is None or job.conversation_id != conversation:
            return None
        view = self._job_view(job)
        if job.kind == "root":
            children = self.store.children(job)
            view.delegated = job.root_job_id in self._delegated_roots(children)
            view.children = [self._job_view(item) for item in children if item.status not in TERMINAL]
        return view

    @staticmethod
    def _entry_active(conversation: str, jobs: list[Job]) -> Job | None:
        return next((
            job for job in jobs if job.actor_session_key == conversation
            and (job.status == "running" or (job.kind in {"message", "decision", "answer"} and job.status == "queued"))
        ), None)

    def get_session(self, conversation: str) -> SessionView:
        with self.store.read_snapshot():
            return self._session_view(conversation)

    def _session_view(self, conversation: str) -> SessionView:
        state = self.read_state(conversation)
        user_id, session_id = conversation_parts(conversation)
        view = SessionView(
            user_id=user_id, session_id=session_id, messages=state.messages(self.store.history.report_ids(conversation)),
        )
        jobs = self.store.session_jobs(conversation)
        current = self.store.active_root(conversation)
        active_jobs = [job for job in jobs if current and job.root_job_id == current.job_id]
        running = self._entry_active(conversation, active_jobs)
        if running is not None:
            view.active = True
            view.turn_id = running.turn_id
        view.pending = self._pending_approval(conversation, state, active_jobs)
        for job in active_jobs:
            if job.status == "waiting_user_input" and job.reply_id == state.reply_id:
                view.clarification = state.question(job.root_job_id)
                break
        roots = self.store.session_jobs(conversation, roots=True)
        ongoing = [job for job in roots if job.status not in TERMINAL]
        if current:
            ongoing.sort(key=lambda job: job.job_id != current.job_id)
        recent = [job for job in roots if job.status in TERMINAL][:8]
        view.jobs = [self._job_view(job) for job in ongoing + recent]
        delegated = self._delegated_roots(jobs)
        for root in view.jobs:
            root.delegated = root.root_job_id in delegated
        view.busy = bool(ongoing or view.pending)
        view.working = sorted({
            name for job in jobs if job.status not in TERMINAL and (name := job.member_name)
        })
        return view

    def _pending_approval(
        self, conversation: str, entry: SessionSnapshot, jobs: list[Job],
    ) -> PendingApproval | None:
        for job in jobs:
            if job.status != "waiting_approval" or self.store.decision_job(conversation, job.reply_id) is not None:
                continue
            state = self.read_state(job.actor_session_key) if job.is_member else entry
            if state.reply_id == job.reply_id and (pending := state.approval(job.root_job_id)):
                return pending
        # 兼容升级前只有快照的审批。
        if not jobs and entry.reply_id and self.store.decision_job(conversation, entry.reply_id) is None:
            return entry.approval()
        return None
