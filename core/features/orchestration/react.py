"""将 Leader 的首步决策转换为 AgentScope 处理的内置工具调用。"""

from typing import Literal
from uuid import uuid4

from agentscope.message import SystemMsg, TextBlock, ToolCallBlock
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse
from pydantic import BaseModel, Field, ValidationError

from core.contracts.jobs import Job, JobConflict
from core.contracts.sessions import AnswerText, Clarification, Identifier
from core.features.context.tools import COMPRESS_TOOL, compression_call
from core.features.interaction.ask_user import AskUser
from core.features.mailbox.coordination import DelegationPolicy, ExecutionContext
from core.features.mailbox.operations import BatchPolicy, OperationScope
from core.features.mailbox.tools import ASK_TOOL, assignment_key, require_deliveries
from core.features.mailbox.turn import DeliveryError
from core.sdk.model_calls import ActionDecision, decide

from .ports import OrchestrationStore


class Assignment(OperationScope):
    to: Identifier = Field(description="名册中的专家全名")
    brief: AnswerText = Field(description="明确的交付目标、用户原始约束和必要上下文")
    assignment_no: int = Field(default=1, ge=1, description="本任务内同一专家首次分工为 1")

    @property
    def identity(self) -> tuple:
        goals = tuple(tuple(sorted(goal.items())) for goal in self.goals)
        return self.to, goals or DelegationPolicy.query_key(self.brief, self.attachments)


class LeaderPlan(ActionDecision):
    payloads = {"delegate": "assignments", "clarify": "clarification", "direct": None, COMPRESS_TOOL: None}
    action: Literal["delegate", "clarify", "direct", "compress_context"] = Field(description=(
        "用户明确要求整理上下文时可先选一次 compress_context，收到工具结果后继续原请求。"
        "根据最新用户请求选择下一步。需要专家查询最新数据或执行操作时选 delegate 并填写 assignments，"
        "即使历史里有相似的任务也需重新委派。分析已有快照、操作自己的文件或做独立计算时可选 direct，"
        "再使用当前可见的结果、工作空间或计算工具。"
        "若委派分析，在 attachments 明确列出结果 ID。缺少必要信息，或同一指代在多个列表中对应不同对象且用户没指定口径，"
        "选 clarify 并填写 clarification。"
        "无需获取新数据的对话、解释或能力限制说明也可选 direct。"
    ))
    assignments: list[Assignment] = Field(default_factory=list, min_length=1)
    clarification: Clarification | None = None

    @property
    def trace_action(self) -> str:
        return self.action


def _call(name: str, arguments: BaseModel) -> ToolCallBlock:
    # 是否分开交付只参与投信前的规划，不能作为信箱工具的执行参数。
    payload = arguments.model_dump_json(exclude={"separate_delivery"})
    return ToolCallBlock(id=uuid4().hex, name=name, input=payload)


class LeaderRouting(MiddlewareBase):
    """首次输入做结构化决策。收信后根据当前交付进度决定是否还需要模型。"""

    def __init__(self, store: OrchestrationStore, job: Job, members: set[str], batches: BatchPolicy = BatchPolicy()):
        self.batches = batches
        self.store = store
        self.job = job
        self.members = members
        self.required_mail: set[str] = set()
        self._recipients: tuple[str, ...] = ()
        self._draft_context: ExecutionContext | None = None
        self.routed = not job.answering and (job.kind != "message" or job.input_bound)
        self.delivered_receipt = False

    @staticmethod
    def _distinct(items: list[Assignment], context: ExecutionContext) -> list[Assignment]:
        """本批和已有分工使用相同判定，避免要求一份主动省略的投递回执。"""
        policy = DelegationPolicy(context)
        work = {}
        targets_by_member = {}
        used = {(a.member, a.number) for a in context.assignments}
        for item in items:
            eligible = [
                policy.allows(item.to, goal, item.brief, item.attachments)
                for goal in item.goals or [None]
            ]
            if not any(eligible):
                continue
            key = item.identity
            if key in work:
                if set(item.attachments) != set(work[key].attachments):
                    raise DeliveryError("同一操作目标附带了不同资料，请合并为一份明确的分工。")
                if item.review_required:
                    work[key].review_required = True
                continue
            # 整份重复可幂等跳过。部分重叠时，拆出剩余目标会改变原分工，跳过整份又会丢项。
            previous = targets_by_member.setdefault(item.to, [])
            if not all(eligible) or any(goal in previous for goal in item.goals):
                raise DeliveryError(f"「{item.to}」的操作目标与其他分工重叠，本批未投递。请核对现有分工。")
            previous.extend(item.goals)
            # 编号是投递键。不同查询或操作目标撞号时，在写入检查点前分配空闲编号。
            assignment = item.model_copy()
            while (item.to, assignment.assignment_no) in used:
                assignment.assignment_no += 1
            used.add((item.to, assignment.assignment_no))
            work[key] = assignment
        return list(work.values())

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        """在 SDK 调用工具前整批检查，避免超限异常被工具层转成普通模型输入。"""
        self._draft_context = None
        async for event in next_handler(**input_kwargs):
            yield event
        calls = [c for c in agent.state.get_unfinished_tool_calls(agent.name) if c.name == ASK_TOOL]
        if calls:
            self._prepare_calls(calls)

    def _delivery_key(self, item: Assignment) -> str:
        return assignment_key(self.store.member_address(item.to), item.assignment_no)

    def _prepare_calls(self, calls: list[ToolCallBlock]) -> None:
        proposals = []
        for call in calls:
            try:
                item = Assignment.model_validate_json(call.input)
            except ValidationError:
                continue  # 无效参数仍由 SDK 处理。
            if self._draft_context is None and item.to not in self.members:
                # 只有已保存的中断调用可解析旧名称。新分工仍必须使用当前名册。
                current = self.store.member_display(item.to)
                if current not in self.members:
                    raise DeliveryError("原分工的专家不在当前团队，不能改派该调用。")
                item = item.model_copy(update={"to": current})
                call.input = item.model_dump_json(exclude={"separate_delivery"})
            if item.to in self.members:
                proposals.append((call, item))
        context = self._draft_context
        if context is None:
            # 信箱中间件恢复原工具调用时会跳过模型。已提交的投递沿用原键，不能重新编号。
            context = ExecutionContext.from_jobs(self.job, self.store.children(self.job))
            keys = {self._delivery_key(item) for _, item in proposals}
            keys = {key for key in keys if not self.store.has_delivery(self.job, key)}
        else:
            # 后续回信也可能触发模型直接调用 ask_expert，沿用首批分工的编号规则。
            draft = self._distinct([item for _, item in proposals], context)
            mapped = {item.identity: item for item in draft}
            for call, item in proposals:
                assigned = mapped.get(item.identity)
                if assigned and assigned != item:
                    call.input = assigned.model_dump_json(exclude={"separate_delivery"})
            keys = {self._delivery_key(item) for item in draft}
        try:
            DelegationPolicy.require_capacity(len(context.assignments), len(keys))
        except JobConflict as exc:
            raise DeliveryError(str(exc)) from exc
        self.required_mail.update(keys)

    async def on_model_call(self, agent, input_kwargs, next_handler):
        context = ExecutionContext.from_jobs(self.job, self.store.children(self.job))
        self._draft_context = context
        if self.routed and (receipt := context.receipt()):
            self.delivered_receipt = True
            return ChatResponse(content=[TextBlock(text=receipt)], is_last=True)
        if progress := context.prompt():
            system, *rest = input_kwargs["messages"]
            prompt = SystemMsg("system", system.get_text_content() + "\n" + progress)
            input_kwargs = {**input_kwargs, "messages": [prompt, *rest]}
        if self.routed:
            # 首批投递完成后只发布可证实的进度。信箱可能已合并快速回信，这时仍须处理回信。
            if self._recipients and not self.store.received_mail(self.job):
                require_deliveries(self.store, self.job, self.required_mail)
                progress = "已将分工发给" + "、".join(self._recipients) + "，正在等待回信。"
                return ChatResponse(content=[TextBlock(text=progress)], is_last=True)
            return await next_handler(**input_kwargs)

        plan = await decide(
            input_kwargs["current_model"], input_kwargs["messages"], LeaderPlan,
            stage="首步决策", store=self.store, job=self.job,
        )
        if plan.action == COMPRESS_TOOL:
            return compression_call()
        if any(item.to not in self.members for item in plan.assignments):
            raise ValueError("分工对象不在团队名册中，未投递。")
        assignments = self._distinct(plan.assignments, context)
        if targets := self.batches.combine({a.to for a in assignments}, assignments):
            brief = "\n".join(a.brief for a in assignments)
            if len(brief) <= 1500:
                first = assignments[0]
                assignments = [Assignment(to=first.to, brief=brief, targets=targets, assignment_no=first.assignment_no)]
        self.required_mail.update(self._delivery_key(item) for item in assignments)
        self._recipients = tuple(dict.fromkeys(item.to for item in assignments))
        self.routed = True
        if plan.action == "direct" or (plan.action == "delegate" and not assignments):
            return await next_handler(**input_kwargs)
        calls = ([_call(AskUser.name, plan.clarification)] if plan.clarification
                 else [_call(ASK_TOOL, item) for item in assignments])
        return ChatResponse(content=calls, is_last=True)
