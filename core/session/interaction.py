"""校验澄清和审批的身份，使用原角色和原断点续接。"""

from dataclasses import dataclass

from core.domain.jobs import JobConflict
from core.ports.session import ConversationStore, SnapshotReader
from core.schemas import Answer, Decision, TurnAccepted

from .lifecycle import SessionConflict, SessionLifecycle, receipt


@dataclass(frozen=True)
class InteractionManager:
    store: ConversationStore
    read_state: SnapshotReader
    lifecycle: SessionLifecycle

    async def answer(self, conversation: str, answer: Answer) -> TurnAccepted:
        with self.store.transaction():
            payload = answer.model_dump(exclude={"request_id"})
            prior = self.store.previous_response(
                conversation, "clarification", answer.reply_id, answer.tool_call_id, answer.request_id, payload,
            )
            if prior:
                return receipt(prior)

            parked = next((job for job in self.store.session_jobs(conversation)
                           if job.status == "waiting_user_input" and job.reply_id == answer.reply_id
                           and job.actor_session_key == conversation), None)
            if parked is None:
                raise JobConflict("该问题已失效，请刷新会话。")
            question = self.read_state(conversation).question(parked.root_job_id)
            if not question or (question.reply_id, question.tool_call_id) != (answer.reply_id, answer.tool_call_id):
                raise JobConflict("当前等待回答的问题已变更。")
            if answer.kind == "choice":
                choices = {option.id: option.label for option in question.options}
                if answer.value not in choices:
                    raise JobConflict("请选择当前问题中的选项。")
                payload["answer"] = choices[answer.value]
            else:
                payload["answer"] = answer.value
            job = self.store.enqueue_answer(parked, payload, answer.request_id)
        return await self.lifecycle.accept(job)

    async def decide(self, conversation: str, decision: Decision) -> TurnAccepted:
        with self.store.transaction():
            prior = self.store.previous_response(
                conversation, "approval", decision.reply_id, decision.tool_call_id, decision.request_id,
                {"approved": decision.approved},
            )
            if prior:
                return receipt(prior)
            parked = self.store.waiting_job(conversation, decision.reply_id)
            if not parked:
                state = self.read_state(conversation)
                if state.reply_id != decision.reply_id or not state.approval_calls():
                    raise SessionConflict("这条审批已失效，请刷新会话。")
            job = self.store.enqueue_decision(
                conversation, decision.reply_id, decision.approved, decision.request_id,
                tool_call_id=decision.tool_call_id,
            )
        return await self.lifecycle.accept(job)

    async def approve(self, conversation: str, reply_id: str, request_id: str | None = None,
                      *, tool_call_id: str | None = None) -> TurnAccepted:
        return await self.decide(conversation, Decision(
            reply_id=reply_id, tool_call_id=tool_call_id, approved=True, request_id=request_id,
        ))

    async def reject(self, conversation: str, reply_id: str, request_id: str | None = None,
                     *, tool_call_id: str | None = None) -> TurnAccepted:
        return await self.decide(conversation, Decision(
            reply_id=reply_id, tool_call_id=tool_call_id, approved=False, request_id=request_id,
        ))
