"""将一条已受理的交互转换为 SDK 输入，并验证该调用的执行结果。"""

from dataclasses import dataclass

from agentscope.event import (
    ConfirmResult,
    ExternalExecutionResultEvent,
    ToolResultEndEvent,
    UserConfirmResultEvent,
)
from agentscope.message import Msg, ToolCallBlock, ToolCallState, ToolResultBlock, ToolResultState, UserMsg
from agentscope.state import AgentState

from core.contracts.interactions import Pause
from core.contracts.jobs import Job
from core.contracts.outcomes import CONFIRMED_FAILURE
from core.features.assistance.models import ASSIST_TOOL, AssistanceRequest, AssistanceResult, CommunicationPolicy
from core.features.assistance.tools import assistance_event
from core.sdk.state import ROOT_METADATA, read_pause

from .approval import pending_calls
from .ask_user import answer_event, pending_question
from .ports import ResumeStore


@dataclass(frozen=True)
class Continuation:
    job: Job
    pause: Pause | None
    response: dict
    requires_effect: bool = False

    @classmethod
    def load(
        cls, store: ResumeStore, job: Job, state: AgentState, effect_tools: frozenset[str],
        communication: CommunicationPolicy = CommunicationPolicy(),
    ) -> "Continuation":
        if not job.resuming:
            return cls(job, None, {})
        if job.resume_kind == "assistance":
            pause, result = store.assistance_result(job)
            if (job.kind != "inbox" or not job.identity or pause.reply_id != job.reply_id
                    or pause.kind != "assistance" or pause.name != ASSIST_TOOL):
                raise RuntimeError("协助结果与原执行项不匹配。")
            request = AssistanceRequest.model_validate_json(pause.arguments)
            if not communication.permits(job.identity.role_id, request.agent):
                result = AssistanceResult(status="blocked", content="当前策略已停用该协助路由。")
            return cls(job, pause, result.model_dump(mode="json"))
        if job.resume_kind:
            item = store.interactions.by_turn(job.turn_id)
            if not item or item.job_id != job.job_id or not item.response or item.pause.reply_id != job.reply_id:
                raise RuntimeError("未找到对应执行轮次的交互记录。")
            # 旧版本可能已按外部调用启动操作，缺少本地凭据时仍须禁止重放。
            local = item.effect_committed or (item.pause.name in effect_tools and not item.effect_started)
            return cls(job, item.pause, item.response, bool(item.response.get("approved") and local))

        # 升级前排队的恢复工作仍可处理单个明确的旧调用。
        response = job.payload
        pause = read_pause(state, "approval" if job.deciding else "clarification")
        expected = response.get("tool_calls")
        if (pause.reply_id != job.reply_id or (expected and expected != {pause.tool_call_id: pause.name})
                or (job.answering and response.get("tool_call_id") != pause.tool_call_id)):
            raise RuntimeError("无法安全匹配旧版交互记录。")
        return cls(job, pause, response, bool(response.get("approved") and pause.name in effect_tools))

    def matches(self, state: AgentState) -> bool:
        if not self.pause or self.pause.reply_id != state.reply_id:
            return False
        return any(
            c.id == self.pause.tool_call_id and c.name == self.pause.name and c.input == self.pause.arguments
            for c in state.get_awaiting_tool_calls()
        )

    def input(self, state: AgentState, allowed: frozenset[str]) -> (
        Msg | UserConfirmResultEvent | ExternalExecutionResultEvent | None
    ):
        if self.pause:
            if not self.matches(state):
                raise RuntimeError("交互断点或工具参数已变更。")
            if self.job.resume_kind == "assistance":
                return assistance_event(self.pause, self.response)
            if self.job.answering:
                question = pending_question(state, self.job.root_job_id)
                if not question or question.tool_call_id != self.pause.tool_call_id:
                    raise RuntimeError("澄清问题已变更。")
                return answer_event(question, self.response)
            calls = pending_calls(state, allowed)
            if len(calls) != 1 or calls[0].id != self.pause.tool_call_id:
                raise RuntimeError("本次只能确认一个已授权的工具调用。")
            return UserConfirmResultEvent(
                reply_id=self.pause.reply_id,
                confirm_results=[ConfirmResult(tool_call=calls[0], confirmed=self.response["approved"])],
            )
        if self.job.kind == "message" and not self.job.input_bound:
            return UserMsg(name="user", content=self.job.payload["text"], id=self.job.job_id,
                           metadata={ROOT_METADATA: self.job.root_job_id})
        return None

    def begin(self, store: ResumeStore) -> bool:
        if not self.job.resume_kind or not self.response.get("approved") or self.requires_effect:
            return True
        return store.begin_external(self.job)

    def uncertain_write(self, event: ToolResultEndEvent) -> bool:
        """已获批准但没有确定回执的调用不能进入后续推理、交付或第二次审批。"""
        return bool(
            not self.requires_effect and self.pause and self.response.get("approved")
            and event.reply_id == self.pause.reply_id and event.tool_call_id == self.pause.tool_call_id
            and event.state == ToolResultState.ERROR and event.metadata.get(CONFIRMED_FAILURE) is not True
        )

    def completed(self, store: ResumeStore, state: AgentState) -> bool:
        if not self.pause:
            return True
        current = store.get_job(self.job.job_id)
        if (not current or current.turn_id != self.job.turn_id or current.owner_id != self.job.owner_id
                or current.attempts != self.job.attempts):
            return False
        results = [
            b for m in state.context if m.id == self.pause.reply_id for b in m.content
            if isinstance(b, ToolResultBlock) and b.id == self.pause.tool_call_id and b.name == self.pause.name
        ]
        expected = ToolResultState.DENIED if self.response.get("approved") is False else ToolResultState.SUCCESS
        if len(results) != 1:
            return False
        if self.response.get("approved") and results[0].state == ToolResultState.ERROR:
            return results[0].metadata.get(CONFIRMED_FAILURE) is True and not self._committed(store)
        return results[0].state == expected and (not self.requires_effect or self._committed(store))

    def _committed(self, store: ResumeStore) -> bool:
        if self.job.resume_kind:
            return store.interactions.by_turn(self.job.turn_id).effect_committed
        return bool(store.get_job(self.job.job_id).effect_committed)

    def reconcile_commit(self, store: ResumeStore, state: AgentState) -> bool:
        """恢复已提交的本地回执。返回是否有可供模型继续处理的原始输出。"""
        if not self.requires_effect or not self.matches(state):
            return False
        output = None
        if self.job.resume_kind:
            receipt = store.interactions.by_turn(self.job.turn_id)
            if not receipt or receipt.pause != self.pause or not receipt.effect_committed:
                return False
            output = receipt.effect_output
        elif not self._committed(store):
            return False
        reply = state.get_reply_message()
        call = next(c for c in pending_calls(state) if c.id == self.pause.tool_call_id)
        call.state = ToolCallState.FINISHED
        state.append_context(reply.name, [ToolResultBlock(
            id=call.id, name=call.name, state=ToolResultState.SUCCESS, output=output or "本地事务已提交，原工具输出未保存。",
        )])
        return output is not None

    def pending_actions(self, state: AgentState, allowed: frozenset[str]) -> list[ToolCallBlock]:
        """仅恢复已排入同轮、尚未发起审批的调用，不回放已经有结果的动作。"""
        if self.job.attempts < 2:
            return []
        return [
            b for m in state.context if m.id == self.job.reply_id for b in m.content
            if isinstance(b, ToolCallBlock) and b.state == ToolCallState.PENDING and b.name in allowed
            and not any(isinstance(r, ToolResultBlock) and r.id == b.id for r in m.content)
        ]
