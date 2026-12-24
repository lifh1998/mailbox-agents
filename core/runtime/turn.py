"""一次领取对应一次执行。轮次之间只通过已提交的状态和交互记录续接。"""

from contextlib import aclosing

from agentscope.agent import Agent, InjectionConfig
from agentscope.event import (
    ReplyEndEvent,
    RequireExternalExecutionEvent,
    RequireUserConfirmEvent,
    ToolResultEndEvent,
)
from agentscope.message import ToolCallBlock
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason

from core.contracts.jobs import TERMINAL, Job, JobStopped
from core.contracts.sessions import PendingQuestion
from core.contracts.work import conversation_transaction, run_storage
from core.features.assistance.models import ASSIST_TOOL, AssistanceRequest
from core.features.context.manager import ContextManager
from core.features.context.tools import compression_tool
from core.features.interaction.approval import pending_calls
from core.features.interaction.ask_user import pending_question
from core.features.interaction.continuation import Continuation
from core.features.mailbox.middleware import MailboxMiddleware
from core.features.mailbox.tools import require_deliveries
from core.features.mailbox.turn import DeliveryError, MemberAnswer
from core.features.memory.tools import MemoryTools
from core.features.workspace.service import WorkspaceSession
from core.features.workspace.tools import WorkspaceTools
from core.sdk.checkpoint import CheckpointMiddleware
from core.sdk.messages import final_answer_text
from core.sdk.state import ANSWER_TURN, JOB_METADATA, ROOT_METADATA, has_delivery_draft, read_pause, tag_reply

from .artifact_capture import ArtifactMiddleware
from .configuration import AgentConfiguration
from .events import TurnEvents
from .storage import Storage


class AgentTurn:
    """本轮的执行状态只属于当前 Job，运行器可同时处理多个会话。"""

    def __init__(
        self, job: Job, state: AgentState, config: AgentConfiguration, store: Storage, output: TurnEvents,
    ) -> None:
        self.job = job
        self.state = state
        self.config = config
        self.store = store
        self.output = output
        self.reply_error: str | None = None
        self.continuation = Continuation.load(
            store, job, state, config.approval_effect_tools, communication=config.communication,
        )

    async def execute(self) -> bool:
        """先核实断点和交付，再决定是否需要进入 SDK。返回值表示是否成功结算当前租约。"""
        job, state, config = self.job, self.state, self.config
        delivery = config.required_delivery_key
        await run_storage(self.store, self.continuation.reconcile_commit, self.store, state)
        delivered = delivery and await run_storage(self.store, self.store.has_delivery, job, delivery)
        resume = self.continuation.matches(state)
        resumable = config.approval_tools | {ASSIST_TOOL} if job.is_member else config.approval_tools
        replay = [] if resume else self.continuation.pending_actions(state, resumable)
        if delivered or (job.resuming and not resume):
            if not await run_storage(self.store, self.continuation.completed, self.store, state):
                return await self._finish("interrupted", detail="无法核实上次交互结果，已停止以避免重复操作。")
            if delivered:
                return await self._finish("succeeded", state)
        if has_delivery_draft(state, job):
            # 正文已确认，尚未来得及投递。重试只处理交接，不重复推理或执行工具。
            if not config.mailbox:
                return await self._finish("interrupted", detail="当前分工缺少交付配置，无法恢复投递。")
            return await self._complete()
        if not resume and state.has_awaiting_tool_calls():
            # 在工具断点保存后、工作状态更新前发生过中断。
            if len(pending_calls(state, config.approval_tools)) == 1:
                return await self._finish("waiting_approval", state)
            if pending_question(state, job.root_job_id) and not job.is_member:
                return await self._finish("waiting_user_input", state)
            if job.is_member and any(c.name == ASSIST_TOOL for c in state.get_awaiting_tool_calls()):
                return await run_storage(self.store, self._park_assistance)
            raise RuntimeError("恢复时无法识别工具断点。")
        # 获批、拒绝或已提交的工具结果只是后续推理的输入。只有本轮已完成的正文才可直接结算。
        if job.deciding and not resume and not replay and self._answer_ready():
            return await self._finish("succeeded", state)
        return await self._run_model(resume, replay)

    def _answer_ready(self) -> bool:
        reply = self.state.get_reply_message()
        return bool(
            not self.job.is_member and reply
            and reply.metadata.get(ROOT_METADATA) == self.job.root_job_id
            and reply.metadata.get(JOB_METADATA) == self.job.job_id
            and reply.metadata.get(ANSWER_TURN) == self.job.turn_id and final_answer_text(reply)
        )

    def decision_delivered(self) -> bool:
        """收尾异常时仅认可已投递的专家回信或本轮已核实的 Leader 答复。"""
        delivery = self.config.required_delivery_key
        return (
            self.job.deciding and not self.state.has_awaiting_tool_calls()
            and (self.store.has_delivery(self.job, delivery) if delivery else self._answer_ready())
            and self.continuation.completed(self.store, self.state)
        )

    async def _checkpoint(self, state: AgentState) -> None:
        if self.config.commit:
            # 计划决策与其展示文本一起提交，避免重启后保留尚未派发的分工。
            return
        tag_reply(state, self.job)
        await run_storage(self.store, self.store.checkpoint_job, self.job, state)

    async def _finish(self, status: str, state: AgentState | None = None, detail: str | None = None) -> bool:
        return await run_storage(self.store, self.store.finish_job, self.job, status, state, detail)

    def _settle(self, status: str) -> bool:
        if not self.config.commit:
            return self.store.finish_job(self.job, status, self.state)
        with conversation_transaction(self.store, self.job.conversation_id):
            self.config.commit()
            # 计划分工和汇总工作在 commit 里才入队，不能提前把派发进度当成最终答复。
            if status == "succeeded" and self._last_leader_turn():
                self._mark_answer()
            if not self.store.finish_job(self.job, status, self.state):
                raise JobStopped(self.job.job_id)
        return True

    def _last_leader_turn(self) -> bool:
        return not self.job.is_member and all(
            item.job_id == self.job.job_id or item.status in TERMINAL for item in self.store.children(self.job)
        )

    def _mark_answer(self) -> None:
        reply = self.state.get_reply_message()
        if reply is None:
            raise DeliveryError("Leader 未产生答复，请核对已执行的操作。")
        reply.metadata[ANSWER_TURN] = self.job.turn_id
        if not self._answer_ready():
            reply.metadata[ANSWER_TURN] = None
            raise DeliveryError("Leader 未产生可交付的完整答复，请核对已执行的操作。")
        reply.finished_reason = ReplyFinishedReason.COMPLETED

    async def _build_agent(self, replay: list[ToolCallBlock]) -> Agent:
        config = self.config
        bindings = []
        if config.workspace:
            session = WorkspaceSession(config.workspace, self.store.artifacts, self.job)
            files = WorkspaceTools(session, self.store)
            await config.toolkit.add_tool(files.build(analysis_only=config.commit is not None))
            bindings.append(files)
        if config.memory and config.memory.config.enable_tools:
            memory = MemoryTools(config.memory, self.state, self.store)
            await config.toolkit.add_tool(memory.build(read_only=config.commit is not None))
            bindings.append(memory)
        await config.serialize_approvals()
        context = await run_storage(
            self.store, ContextManager, self.store, self.job, self.state, config.approval_tools, config.memory,
        )
        if config.allow_compression_tool and not self.job.is_member:
            await config.toolkit.add_tool(compression_tool(context.compress_context))
        mailbox = await run_storage(
            self.store, MailboxMiddleware, self.output.bus, self.store, self.job, self.state,
            config.required_delivery_key, replay,
        )
        return Agent(
            name=config.name, system_prompt=config.system_prompt, model=config.model, state=self.state,
            toolkit=config.toolkit,
            middlewares=[
                self.output.tools, mailbox, ArtifactMiddleware(self.store.artifacts, self.job, config.approval_tools),
                *bindings, context,
                CheckpointMiddleware(self._checkpoint), *config.middlewares,
            ],
            injection_config=InjectionConfig(inject_runtime_state=False),
        )

    async def _run_model(self, resume: bool, replay: list[ToolCallBlock]) -> bool:
        job, config, state = self.job, self.config, self.state
        input_event = self.continuation.input(state, config.approval_tools) if resume or not job.resuming else None
        agent = await self._build_agent(replay)
        if resume and not await run_storage(self.store, self.continuation.begin, self.store):
            return await self._finish("interrupted", detail="上次外部写入的结果未知，已停止，请核对实际状态。")
        completed = False
        parked = False
        async with aclosing(agent.reply_stream(input_event)) as events:
            async for event in events:
                if isinstance(event, ToolResultEndEvent) and self.continuation.uncertain_write(event):
                    tag_reply(state, job)
                    return await self._finish("interrupted", state, "外部写入结果未知，请核对实际状态。")
                if (isinstance(event, RequireExternalExecutionEvent) and len(event.tool_calls) == 1
                        and event.tool_calls[0].name == ASSIST_TOOL):
                    if parked or event.reply_id != state.reply_id:
                        raise RuntimeError("同轮协助断点与当前回复不匹配。")
                    settled = await run_storage(self.store, self._park_assistance, event.tool_calls[0].id)
                    if not settled:
                        return False
                    parked = True
                    continue
                if isinstance(event, (RequireExternalExecutionEvent, RequireUserConfirmEvent)):
                    question = await run_storage(self.store, self._validate_pause, event, parked)
                    status = "waiting_user_input" if question is not None else "waiting_approval"
                    tag_reply(state, job)
                    if question is not None:
                        settled = await run_storage(self.store, self._settle, status)
                    else:
                        settled = await self._finish(status, state)
                    if not settled or (await run_storage(self.store, self.store.get_job, job.job_id)).status != status:
                        return settled
                    parked = True
                    if config.stream_answer:
                        await self.output.bus.flush_segment()
                    if isinstance(event, RequireUserConfirmEvent):
                        await self.output.approval(config, event)
                    elif question is not None:
                        await self.output.emit("clarification", question.model_dump())
                elif isinstance(event, ReplyEndEvent):
                    # 框架先发送通用错误事件，随后才抛出原始异常。消费完事件流再收尾。
                    completed = event.finished_reason == ReplyFinishedReason.COMPLETED
                    if not completed:
                        self.reply_error = event.error.message if event.error else str(event.finished_reason)
                else:
                    await self.output.observe(event, config, state)
        if parked:
            return True
        if not completed:
            raise RuntimeError(self.reply_error or "Agent 轮次未正常结束。")
        return await self._complete()

    def _park_assistance(self, call_id: str | None = None) -> bool:
        """协助只能由原分工发起。断点交给持久调度器，前端不接收用户答题事件。"""
        job, state = self.job, self.state
        pause = read_pause(state, "assistance")
        if (job.kind != "inbox" or not job.is_member or pause.name != ASSIST_TOOL
                or (call_id is not None and call_id != pause.tool_call_id)
                or len(state.get_awaiting_tool_calls()) != 1):
            raise RuntimeError("协助调用与当前专家分工不匹配。")
        if not self.continuation.completed(self.store, state):
            raise RuntimeError("上一项工具调用未完成，无法继续协助。")
        request = AssistanceRequest.model_validate_json(pause.arguments)
        tag_reply(state, job)
        return self.store.park_assistance(job, state, pause, request, self.config.communication)

    def _validate_pause(
        self, event: RequireExternalExecutionEvent | RequireUserConfirmEvent, parked: bool,
    ) -> PendingQuestion | None:
        """只有上一项交互已有凭据，才允许同一执行项再次挂起。"""
        job, state = self.job, self.state
        if isinstance(event, RequireExternalExecutionEvent):
            question = pending_question(state, job.root_job_id)
            if (parked or job.actor_session_key != job.conversation_id
                    or not question or question.reply_id != event.reply_id
                    or [call.id for call in event.tool_calls] != [question.tool_call_id]):
                raise RuntimeError("当前角色无法发起这项澄清。")
            if not self.continuation.completed(self.store, state):
                raise RuntimeError("审批工具尚未完成，无法继续澄清。")
            return question
        if (parked or event.reply_id != state.reply_id or len(event.tool_calls) != 1
                or event.tool_calls[0].name not in self.config.approval_tools
                or len(pending_calls(state)) != 1):
            raise RuntimeError("当前角色只能发起单项工具审批。")
        if not self.continuation.completed(self.store, state):
            raise RuntimeError("上一项交互未完成，无法发起下一项审批。")
        return None

    async def _complete(self) -> bool:
        job, state, config = self.job, self.state, self.config
        await run_storage(self.store, require_deliveries, self.store, job, config.required_mail)
        if not await run_storage(self.store, self.continuation.completed, self.store, state):
            raise RuntimeError("审批工具未完成操作，或所需的写入凭据没有提交。")
        if config.mailbox and not await run_storage(self.store, self.store.has_delivery, job, config.mailbox.delivery_key):
            text = MemberAnswer.text(state, job)
            if not has_delivery_draft(state, job):
                MemberAnswer.mark_ready(state, job)
                await run_storage(self.store, self.store.checkpoint_job, job, state)
            await config.mailbox.report_to_requester(text)
            if not await run_storage(self.store, self.store.has_delivery, job, config.mailbox.delivery_key):
                raise DeliveryError(f"「{config.name}」的回信尚未提交，请查看执行日志。")
        tag_reply(state, job)
        final = (config.finalize is not None or not config.commit) and await run_storage(self.store, self._last_leader_turn)
        if config.finalize and final:
            await self.output.emit("activity", {"kind": "finalizing"})
            await config.finalize(state)
        if not config.commit and final:
            self._mark_answer()
            if job.deciding:
                # 审批动作已经执行，重启后可直接用通过交付检查的正文结算。
                await run_storage(self.store, self.store.checkpoint_job, job, state)
        return await run_storage(self.store, self._settle, "succeeded")
