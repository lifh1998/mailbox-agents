"""将 Leader 的首步决策转换为 AgentScope 处理的内置工具调用。"""

from typing import Literal
from uuid import uuid4

from agentscope.message import SystemMsg, TextBlock, ToolCallBlock
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse
from pydantic import BaseModel, Field

from core.agents.mailbox import ASK_TOOL
from core.agents.mailbox.tools import assignment_key, require_deliveries
from core.agents.model_calls import ActionDecision, decide
from core.agents.tools.ask_user import AskUser
from core.agents.tools.compress_context import COMPRESS_TOOL, compression_call
from core.domain.coordination import DelegationPolicy, ExecutionContext
from core.domain.jobs import Job
from core.domain.operations import BatchPolicy, OperationScope
from core.ports.storage import Storage
from core.schemas import AnswerText, Clarification, Identifier


class Assignment(OperationScope):
    to: Identifier = Field(description="名册中的专家全名")
    brief: AnswerText = Field(description="明确的交付目标、用户原始约束和必要上下文")
    assignment_no: int = Field(default=1, ge=1, description="本任务内同一专家首次分工为 1")


class LeaderPlan(ActionDecision):
    payloads = {"delegate": "assignments", "clarify": "clarification", "direct": None, COMPRESS_TOOL: None}
    action: Literal["delegate", "clarify", "direct", "compress_context"] = Field(description=(
        "用户明确要求整理上下文时可先选一次 compress_context，收到工具结果后继续原请求。"
        "根据最新用户请求选择下一步。需要专家查数据或执行操作时选 delegate 并填写 assignments，"
        "即使历史里有相似的任务也需重新委派。缺少必要信息，或同一指代在多个列表中对应不同对象且用户没指定口径，"
        "选 clarify 并填写 clarification。"
        "只有无需执行操作、无需获取新数据的对话、解释或能力限制说明才选 direct。"
    ))
    assignments: list[Assignment] = Field(default_factory=list, min_length=1)
    clarification: Clarification | None = None


def _call(name: str, arguments: BaseModel) -> ToolCallBlock:
    # 是否分开交付只参与投信前的规划，不能作为信箱工具的执行参数。
    payload = arguments.model_dump_json(exclude={"separate_delivery"})
    return ToolCallBlock(id=uuid4().hex, name=name, input=payload)


class LeaderRouting(MiddlewareBase):
    """首次输入做结构化决策。收信后根据当前交付进度决定是否还需要模型。"""

    def __init__(self, store: Storage, job: Job, members: set[str], batches: BatchPolicy = BatchPolicy()):
        self.batches = batches
        self.store = store
        self.job = job
        self.members = members
        self.required_mail: set[str] = set()
        self._recipients: tuple[str, ...] = ()
        self.routed = not job.answering and (job.kind != "message" or job.input_bound)
        self.delivered_receipt = False

    @staticmethod
    def _distinct(items: list[Assignment], context: ExecutionContext) -> list[Assignment]:
        """本批和已有分工使用相同判定，避免要求一份主动省略的投递回执。"""
        policy = DelegationPolicy(context)
        work = {}
        used = {(a.member, a.number) for a in context.assignments}
        for item in items:
            if not all(policy.allows(item.to, goal, item.brief) for goal in item.goals or [None]):
                continue
            identity = tuple(tuple(sorted(goal.items())) for goal in item.goals) or policy.query_key(item.brief)
            key = item.to, identity
            if key in work:
                if item.review_required:
                    work[key].review_required = True
                continue
            # 只在尚未投递的草案中消除不同操作目标的编号冲突。断点重放仍用原编号。
            assignment = item.model_copy()
            if item.goals:
                while (item.to, assignment.assignment_no) in used:
                    assignment.assignment_no += 1
            used.add((item.to, assignment.assignment_no))
            work[key] = assignment
        return list(work.values())

    async def on_model_call(self, agent, input_kwargs, next_handler):
        context = ExecutionContext.from_jobs(self.job, self.store.children(self.job))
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
            stage="分工决策", store=self.store, job=self.job,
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
        self.required_mail.update(assignment_key(item.to, item.assignment_no) for item in assignments)
        self._recipients = tuple(dict.fromkeys(item.to for item in assignments))
        self.routed = True
        if plan.action == "direct" or (plan.action == "delegate" and not assignments):
            return await next_handler(**input_kwargs)
        calls = ([_call(AskUser.name, plan.clarification)] if plan.clarification
                 else [_call(ASK_TOOL, item) for item in assignments])
        return ChatResponse(content=calls, is_last=True)
