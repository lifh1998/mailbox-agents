"""只读查询和对外视图。使用相同的读事务构造会话、计划和交互状态。"""

from collections.abc import Sequence

from core.contracts.identity import conversation_parts, public_actor_key
from core.contracts.jobs import TERMINAL, Job
from core.contracts.sessions import (
    MESSAGE_LIMIT,
    ExecutionEvent,
    JobView,
    MessagePage,
    PendingApproval,
    SessionView,
)

from .ports import (
    AssistanceReader,
    ConversationReader,
    MessagePageReader,
    SessionJobWindow,
    SessionSnapshot,
    SessionWindowReader,
    SnapshotReader,
)

RECENT_ROOT_LIMIT = 8


class SessionQueries:
    def __init__(
        self, store: ConversationReader, read_state: SnapshotReader, *, read_pending: SnapshotReader | None = None,
    ) -> None:
        self.store = store
        self.read_state = read_state
        self.read_pending = read_pending or read_state

    def snapshot(self, conversation: str) -> dict:
        return self.get_session(conversation, limit=MESSAGE_LIMIT).model_dump(mode="json")

    def progress(self, conversation: str) -> dict:
        """总线事件只传递执行状态。消息在建立连接、补偿和整轮结束时下发。"""
        with self.store.read_snapshot():
            view = self._session_view(conversation, limit=0)
            return view.model_dump(mode="json", exclude={"messages", "message_jobs", "next_before"})

    def message_page(self, conversation: str, *, before: int | None, limit: int) -> MessagePage:
        if isinstance(self.store, MessagePageReader):
            self.store.prepare_messages(conversation)
        with self.store.read_snapshot():
            return self._page(conversation, before, limit)

    def _page(self, conversation: str, before: int | None, limit: int) -> MessagePage:
        if not 1 <= limit <= 100 or (before is not None and not 1 <= before < 2**63):
            raise ValueError("消息分页参数无效。")
        paged = isinstance(self.store, MessagePageReader)
        page = self.store.message_page(conversation, before=before, limit=limit) if paged else None
        if page is None:
            # 已在旧版只读快照中或使用自定义存储时，按相同规则分页，不尝试升级事务。
            items = self.read_state(conversation).messages(self.store.history.report_ids(conversation))
            end = min(len(items), before - 1) if before is not None else len(items)
            start = max(0, end - limit)
            page = MessagePage(
                messages=[msg.model_copy(update={"seq": i}) for i, msg in enumerate(items[start:end], start + 1)],
                next_before=start + 1 if start else None,
            )
        # 主任务窗口只留近期八项。随页补充消息所属的任务，首屏无需再读取 /jobs 全部记录。
        ids = tuple(dict.fromkeys(m.root_job_id for m in page.messages if m.root_job_id))
        if ids:
            roots = self.store.roots_by_id(conversation, ids) if paged else (
                job for key in ids if (job := self.store.get_job(key)) and job.conversation_id == conversation
                and job.kind == "root"
            )
            page.message_jobs = [self._job_view(job, with_plan=False) for job in roots]
        return page

    @staticmethod
    def _delegated_roots(jobs: list[Job]) -> set[str]:
        return {
            item.root_job_id for item in jobs
            if item.kind == "inbox" and item.is_member
        }

    def _plan_view(self, root: Job, children: Sequence[Job]) -> dict | None:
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
        # 只公开 Leader 为本步骤指定的授权范围。实际请求和回执状态由 JobView.assistance 单独表示。
        for source, step in zip(snapshot.steps, plan["steps"], strict=True):
            if source.assistance.enabled:
                step["assistance"] = {"enabled": True, "allowed_agents": list(source.assistance.allowed_agents)}
        if root.status not in TERMINAL:
            waiting = {}
            for child in children:
                if child.root_job_id != root.job_id:
                    continue
                approval = child.status == "waiting_approval" and not self.store.decision_job(
                    child.conversation_id, child.reply_id,
                )
                if approval or child.status == "waiting_assistance":
                    waiting[child.payload.get("step_id")] = child.status
            for step in plan["steps"]:
                if step["id"] in waiting:
                    step["status"] = waiting[step["id"]]
        return plan

    def _job_view(self, job: Job, *, with_plan: bool = True, children: Sequence[Job] = ()) -> JobView:
        root = job if job.kind == "root" else self.store.get_job(job.root_job_id)
        payload = root.payload
        show_plan = with_plan and job.kind == "root" and payload.get("mode") == "plan"
        return JobView(
            job_id=job.job_id, root_job_id=job.root_job_id,
            status="cancelling" if job.cancel_requested and job.status == "running" else job.status,
            kind=job.kind,
            mode=payload.get("mode", "react"), requested_mode=payload.get("requested_mode", "react"),
            plan=self._plan_view(root, children) if show_plan else None,
            question=None if job.is_assistance else job.payload.get("text"), attempts=job.attempts,
            last_error=None if job.is_assistance else job.last_error,
            actor_session_key=None if job.is_assistance else public_actor_key(job.display_actor_key),
        )

    def _attach_assistance(self, conversation: str, roots: Sequence[JobView]) -> None:
        if not roots or not isinstance(self.store, AssistanceReader):
            return
        by_root = self.store.assistance_for(conversation, tuple(root.job_id for root in roots))
        for root in roots:
            root.assistance = by_root.get(root.job_id, [])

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
        children = self.store.children(job) if job.kind == "root" else []
        view = self._job_view(job, children=children)
        if job.kind == "root":
            view.delegated = job.root_job_id in self._delegated_roots(children)
            view.children = [self._job_view(item) for item in children if item.status not in TERMINAL]
            self._attach_assistance(conversation, (view,))
        return view

    @staticmethod
    def _entry_active(conversation: str, jobs: list[Job]) -> Job | None:
        return next((
            job for job in jobs if job.actor_session_key == conversation
            and (job.status == "running" or (job.kind in {"message", "decision", "answer"} and job.status == "queued"))
        ), None)

    def get_session(self, conversation: str, *, limit: int | None = None) -> SessionView:
        if limit is not None and isinstance(self.store, MessagePageReader):
            self.store.prepare_messages(conversation)
        with self.store.read_snapshot():
            return self._session_view(conversation, limit=limit)

    def _job_window(self, conversation: str) -> SessionJobWindow:
        if isinstance(self.store, SessionWindowReader):
            return self.store.session_window(conversation, recent_limit=RECENT_ROOT_LIMIT)
        # 兼容仅实现原有历史读取接口的脚本存储。
        roots = self.store.session_jobs(conversation, roots=True)
        jobs = self.store.session_jobs(conversation)
        return SessionJobWindow(
            ongoing=tuple(job for job in roots if job.status not in TERMINAL),
            recent=tuple(job for job in roots if job.status in TERMINAL)[:RECENT_ROOT_LIMIT],
            work=tuple(job for job in jobs if job.status not in TERMINAL),
            delegated=frozenset(self._delegated_roots(jobs)),
        )

    def _session_view(self, conversation: str, *, limit: int | None) -> SessionView:
        state = self.read_state(conversation) if limit is None else self.read_pending(conversation)
        user_id, session_id = conversation_parts(conversation)
        if limit is None:
            page = MessagePage(messages=state.messages(self.store.history.report_ids(conversation)))
        elif limit:
            page = self._page(conversation, None, limit)
        else:
            page = MessagePage(messages=[])
        view = SessionView(
            user_id=user_id, session_id=session_id,
            messages=page.messages, next_before=page.next_before, message_jobs=page.message_jobs,
        )
        window = self._job_window(conversation)
        ongoing = list(window.ongoing)
        if len(ongoing) > 1 and (current := self.store.active_root(conversation)):
            ongoing.sort(key=lambda job: job.job_id != current.job_id)
        active_jobs = [job for job in window.work if ongoing and job.root_job_id == ongoing[0].job_id]
        running = self._entry_active(conversation, active_jobs)
        if running is not None:
            view.active = True
            view.turn_id = running.turn_id
        view.pending = self._pending_approval(conversation, state, active_jobs)
        for job in active_jobs:
            if job.status == "waiting_user_input" and job.reply_id == state.reply_id:
                view.clarification = state.question(job.root_job_id)
                break
        view.jobs = [self._job_view(job, children=window.work) for job in (*ongoing, *window.recent)]
        self._attach_assistance(conversation, view.jobs)
        for root in view.jobs:
            root.delegated = root.root_job_id in window.delegated
        view.busy = bool(ongoing or view.pending)
        view.working = sorted({
            name for job in window.work if (not job.is_assistance or job.identity) and (name := job.member_name)
        })
        return view

    def _pending_approval(
        self, conversation: str, entry: SessionSnapshot, jobs: list[Job],
    ) -> PendingApproval | None:
        for job in jobs:
            if job.status != "waiting_approval" or self.store.decision_job(conversation, job.reply_id) is not None:
                continue
            state = self.read_pending(job.actor_session_key) if job.is_member else entry
            if state.reply_id == job.reply_id and (pending := state.approval(job.root_job_id)):
                return pending
        # 兼容升级前只有快照的审批。
        if (not jobs and entry.reply_id and entry.waiting
                and self.store.decision_job(conversation, entry.reply_id) is None):
            return entry.approval()
        return None
