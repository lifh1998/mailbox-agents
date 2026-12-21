"""将消息、澄清回答和审批决定转换为可执行工作，统一处理重复提交。"""

from dataclasses import dataclass, replace

from core.agents.state import read_pause
from core.domain.identity import MEMBER_SEP
from core.domain.interactions import InteractionKind
from core.domain.jobs import Job, JobConflict
from core.domain.tracing import tool_span

from .history import PostgreSQLHistory
from .interactions import InteractionRepository
from .jobs import JobRepository
from .lifecycle import JobLifecycle
from .states import StateRepository


@dataclass(frozen=True)
class JobAdmission:
    """受理操作由 PostgreSQLStorage 开启事务，校验到入队期间不释放写锁。"""

    jobs: JobRepository
    states: StateRepository
    interactions: InteractionRepository
    history: PostgreSQLHistory
    lifecycle: JobLifecycle

    def enqueue_message(self, conversation: str, text: str, request_id: str | None, mode: str = "react") -> Job:
        if MEMBER_SEP in conversation or mode not in {"auto", "react", "plan"}:
            raise JobConflict("无效的会话标识或执行模式。")
        prior = self.jobs.request_job(conversation, "message", request_id)
        if prior is not None:
            original = self.jobs.get_job(prior.root_job_id).payload
            if prior.payload["text"] != text or original.get("requested_mode", "react") != mode:
                raise JobConflict("请求标识已用于不同输入。")
            history = self.interactions.for_job(prior.job_id)
            return replace(prior, turn_id=history[0].paused_turn_id) if history else prior
        if self.jobs.active_root(conversation):
            raise JobConflict("当前会话还有未结束的任务，请先完成或停止它。")
        root = self.jobs.insert(conversation, "root", payload={
            "text": text, "mode": mode, "requested_mode": mode,
        })
        self.history.record(root, "request", text, actor="用户", name=mode)
        return self.jobs.insert(
            conversation, "message", root.job_id, actor=conversation,
            payload={"text": text}, request_id=request_id,
        )

    def previous_response(self, conversation: str, kind: InteractionKind, reply_id: str,
                          call_id: str | None, request_id: str | None, payload: dict) -> Job | None:
        item = self.interactions.previous(conversation, kind, reply_id, call_id, request_id, payload)
        if item:
            return replace(self.jobs.get_job(item.job_id), turn_id=item.turn_id)
        # 旧客户端重放升级前已受理的请求，仍返回当时的执行回执。
        legacy_kind = "decision" if kind == "approval" else "answer"
        old = self.jobs.request_job(conversation, legacy_kind, request_id)
        if not old:
            old = self.jobs.legacy_response(conversation, legacy_kind, reply_id, call_id)
        if old and (old.reply_id != reply_id or any(old.payload.get(k) != v for k, v in payload.items())
                    or (kind == "approval" and call_id and call_id not in old.payload.get("tool_calls", {}))):
            raise JobConflict("该交互已处理。")
        return old

    def enqueue_decision(
        self, conversation: str, reply_id: str, approved: bool, request_id: str | None, *,
        tool_call_id: str | None = None,
    ) -> Job:
        payload = {"approved": approved}
        prior = self.previous_response(conversation, "approval", reply_id, tool_call_id, request_id, payload)
        if prior:
            return prior
        parked = self.jobs.waiting_job(conversation, reply_id)
        if parked is None:
            if self.jobs.active_root(conversation) or self.states.load(conversation).reply_id != reply_id:
                raise JobConflict("原审批已失效或当前会话仍有其他任务。")
            root = self.jobs.insert(conversation, "root", payload={"legacy": True})
            parked = self.jobs.insert(
                conversation, "message", root.job_id, actor=conversation, reply_id=reply_id,
                status="waiting_approval",
            )
        return self.resume(parked, "approval", tool_call_id, payload, request_id)

    def resume(self, parked: Job, kind: InteractionKind, call_id: str | None,
                response: dict, request_id: str | None) -> Job:
        active = self.jobs.active_root(parked.conversation_id)
        if not active or active.job_id != parked.root_job_id or active.cancel_requested:
            raise JobConflict("该交互不属于当前任务。")
        pause = read_pause(self.states.load(parked.actor_session_key), kind)
        if call_id is not None and pause.tool_call_id != call_id:
            raise JobConflict("该调用已失效，请刷新会话。")
        self.interactions.resolve(parked, pause, response, request_id)
        job = self.jobs.get_job(parked.job_id)
        links = [tool_span(pause.reply_id, pause.tool_call_id)]
        if kind == "approval":
            self.history.record(job, "decision", "同意" if response["approved"] else "拒绝", actor="用户",
                                name=pause.tool_call_id, links=links)
        else:
            self.history.record(job, "answer", response["answer"], actor="用户", name=pause.tool_call_id, links=links)
        self.lifecycle.refresh_root(job.root_job_id)
        return job
