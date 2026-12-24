"""纯计划状态机。只在 Leader 持有的私有副本上修改，不执行工具或写库。"""

from collections.abc import Mapping, Sequence
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from core.contracts.identity import AnswerText, Identifier
from core.contracts.outcomes import ReportStatus, Resolution, Target
from core.features.assistance.models import StepAssistance
from core.features.mailbox.operations import BatchPolicy, OperationScope
from core.features.workspace.models import MAX_ATTACHMENTS, AttachmentId, validate_attachments

MAX_STEPS = 12
MAX_ROUNDS = 3
MAX_VERSIONS = 3
StepId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,32}$")]
StepStatus = Literal[
    "pending", "dispatched", "reviewing", "completed", "blocked", "failed", "rejected", "skipped", "superseded", "interrupted",
]
Phase = Literal["planning", "executing", "reviewing", "summarizing", "completed", "interrupted"]
ReportKind = Literal["result", "question", ReportStatus]
AssistanceRoutes = Mapping[str, frozenset[str]]
BLOCKED = {"blocked", "failed", "rejected", "skipped", "superseded", "interrupted"}
FINISHED = BLOCKED | {"completed"}


class PlanError(ValueError):
    """可反馈给规划器的约束错误，不含信件正文或工具输出。"""


class StepSpec(OperationScope):
    id: StepId = Field(description="本计划内唯一的简短编号，如 s1")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    agent: Identifier = Field(description="团队名册中的专家全名")
    instruction: AnswerText = Field(description="给专家的完整任务，含目标、约束和已知参数")
    assistance: StepAssistance = Field(
        default_factory=StepAssistance,
        description="默认关闭。仅为本步骤可能需要的局部只读补查启用，不代替正式分工或依赖。",
    )
    depends_on: list[StepId] = Field(default_factory=list, max_length=MAX_STEPS)
    attachment_steps: list[StepId] = Field(
        default_factory=list, max_length=MAX_STEPS,
        description="需要转发附件的直接前置步骤 ID，必须属于 depends_on。只依赖文字结论时留空。",
    )

    def validate_assistance(self, routes: AssistanceRoutes) -> None:
        if not self.assistance.enabled:
            return
        if self.targets:
            raise PlanError("多目标批次不能申请专家协助。")
        if not routes.get(self.agent, frozenset()).issuperset(self.assistance.allowed_agents):
            raise PlanError("步骤授权超出团队允许的只读协助方向，请关闭协助或选择已列出的角色 ID。")


class Step(StepSpec):
    status: StepStatus = "pending"
    round: int = 0
    result: str = ""
    result_attachments: list[AttachmentId] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)
    question: bool = False
    supplement: str = ""
    outcome: ReportStatus | None = None
    resolution: Resolution | None = None

    @property
    def delivery_key(self) -> str:
        return f"plan:{self.id}:{self.round}"


class Plan(BaseModel):
    version: int = 1
    phase: Phase = "planning"
    steps: list[Step] = Field(default_factory=list)

    @classmethod
    def create(
        cls, specs: Sequence[StepSpec], members: set[str], *, assistance_routes: AssistanceRoutes | None = None,
    ) -> "Plan":
        plan = cls(steps=[Step(**item.model_dump()) for item in specs])
        plan._validate_graph(members)
        for step in plan.steps:
            step.validate_assistance(assistance_routes or {})
        return plan

    def group_independent(self, batches: BatchPolicy) -> None:
        """仅处理尚未派发且没有任何依赖的初始计划，既有步骤编号不会被重写。"""
        if self.phase != "planning" or any(
            s.depends_on or s.status != "pending" or s.assistance.enabled for s in self.steps
        ):
            return
        targets = batches.combine({s.agent for s in self.steps}, self.steps)
        if targets:
            first = self.steps[0]
            instruction = "\n".join(s.instruction for s in self.steps)
            if len(instruction) <= 1500:
                self.steps = [Step(id=first.id, agent=first.agent, targets=targets, instruction=instruction,
                                   title=f"按顺序处理 {len(targets)} 项独立操作")]

    def _validate_graph(self, members: set[str]) -> None:
        ids = {s.id for s in self.steps}
        if not 1 <= len(self.steps) <= MAX_STEPS or len(ids) != len(self.steps):
            raise PlanError("计划需要 1 至 12 个编号唯一的步骤，已派发的编号不能重复使用。")
        superseded = {s.id for s in self.steps if s.status == "superseded"}
        for step in self.steps:
            if step.agent not in members:
                raise PlanError("专家不在团队名册中，请使用名册中的完整名称。")
            if not set(step.depends_on) <= ids or len(set(step.depends_on)) != len(step.depends_on):
                raise PlanError("计划引用了未知或重复的前置步骤。")
            sources = set(step.attachment_steps)
            if not sources.issubset(step.depends_on) or len(sources) != len(step.attachment_steps):
                raise PlanError("转发附件只允许选择不重复的直接前置步骤。")
            if superseded.intersection(step.depends_on):
                raise PlanError("不能依赖已改派的未完成步骤，请改为依赖替代步骤。")
        try:
            TopologicalSorter({s.id: s.depends_on for s in self.steps}).prepare()
        except CycleError as error:
            raise PlanError("计划存在循环依赖。") from error

    @property
    def reviewing(self) -> Step | None:
        return next((s for s in self.steps if s.status == "reviewing"), None)

    def receive(
        self, step_id: str, kind: ReportKind, result: str, *, resolution: Resolution | None = None,
        attachments: list[str] | None = None,
    ) -> None:
        step = next((s for s in self.steps if s.id == step_id), None)
        if not step or step.status != "dispatched" or self.reviewing:
            raise ValueError("回信与当前执行步骤不匹配。")
        # 已落盘的旧回信沿用 result / question。
        outcome = {"result": "completed", "question": "need_information"}.get(kind, kind)
        if outcome not in {"completed", "no_change", "need_information", "rejected", "blocked", "failed"}:
            raise PlanError("无法识别专家交付状态。")
        step.result_attachments = validate_attachments(attachments)
        step.result = result
        step.outcome = outcome
        step.question = outcome == "need_information"
        if outcome in {"rejected", "blocked", "failed"}:
            step.status = outcome
        elif resolution or step.review_required or step.question:
            step.resolution = resolution
            step.status = "reviewing"
            self.phase = "reviewing"
        else:
            step.status = "completed"

    def resolve(self) -> None:
        """使用本次回执的结论，不能让模型替换结果或伪造写入。"""
        step = self.reviewing
        if not step or not (proof := step.resolution):
            raise PlanError("缺少可核验的本次执行依据，不能直接解决。")
        step.question = False
        step.result = proof.result
        step.outcome = proof.status
        step.status = "completed" if proof.status == "no_change" else proof.status

    def accept(self) -> None:
        if not (step := self.reviewing) or step.question or step.resolution:
            raise PlanError("专家仍有待回答的问题，不能直接通过。")
        step.status = "completed"

    def supplement(
        self, instruction: str, *, target: Target | None = None, targets: list[Target] | None = None,
        attachments: list[str] | None = None,
    ) -> None:
        if not (step := self.reviewing) or step.resolution or not instruction.strip() or step.round >= MAX_ROUNDS:
            raise PlanError("无法追加分工或已达到补充上限。")
        scope = OperationScope(target=target, targets=targets or [], attachments=attachments or [])
        if step.assistance.enabled and scope.targets:
            raise PlanError("获准补查的步骤不能通过补充改成多目标批次。")
        step.supplement = instruction
        step.target, step.targets = scope.target, scope.targets
        if attachments is not None:
            step.attachments = scope.attachments
        step.outcome = None
        step.resolution = None
        step.status = "pending"

    def revise(
        self, remaining: Sequence[StepSpec], members: set[str], *, assistance_routes: AssistanceRoutes | None = None,
    ) -> None:
        """只替换未派发部分，已发出的分工及其回执始终保留。"""
        if self.version >= MAX_VERSIONS or any(s.status == "rejected" for s in self.steps):
            raise PlanError("计划已达到调整上限或包含拒绝记录，不能重排。")
        if not (current := self.reviewing):
            raise PlanError("当前没有待评估的步骤。")
        if current.resolution:
            raise PlanError("请先按本次核验结果解决当前步骤。")
        if current.question and not remaining:
            raise PlanError("专家提出了问题，改派必须指定替代分工。")
        # 新步骤独立授权。已经派发的工作保留快照，运行时再与当前策略取交集。
        for step in remaining:
            step.validate_assistance(assistance_routes or {})
        # 先验证候选图，失败时原图仍可用于纠正。专家提问不构成成功交付。
        kept = [s for s in self.steps if s.status != "pending"]
        status = "superseded" if current.question else "completed"
        retained = [s.model_copy(update={"status": status}) if s is current else s for s in kept]
        candidate = Plan(version=self.version + 1, steps=retained + [Step(**s.model_dump()) for s in remaining])
        candidate._validate_graph(members)
        self.steps, self.version = candidate.steps, candidate.version

    def advance(self) -> list[Step]:
        """返回本次新增的分工。依赖未完成时不派发，拒绝向下游传播。"""
        if self.reviewing:
            return []
        by_id = {s.id: s for s in self.steps}
        order = TopologicalSorter({s.id: s.depends_on for s in self.steps}).static_order()
        ready = []
        for key in order:
            step = by_id[key]
            if step.status != "pending":
                continue
            statuses = {by_id[dep].status for dep in step.depends_on}
            if statuses & BLOCKED:
                step.status = "skipped"
            elif statuses <= {"completed"}:
                step.status = "dispatched"
                step.round += 1
                ready.append(step)
        self.phase = "summarizing" if all(s.status in FINISHED for s in self.steps) else "executing"
        return ready

    def assignment(self, step: Step) -> str:
        parts = [f"分工 #{step.id}（第 {step.round} 次）\n{step.instruction}"]
        if step.supplement:
            parts.extend([f"上次来信\n{step.result}", f"Leader 补充\n{step.supplement}"])
        for previous in self.steps:
            if previous.id in step.depends_on:
                parts.append(f"前置步骤 {previous.id} 的结果\n{previous.result}")
        return "\n\n".join(parts)

    def assignment_attachments(self, step: Step) -> list[str]:
        """从本计划已接收的结果解析附件，不从信件正文推断授权。"""
        by_id = {s.id: s for s in self.steps}
        selected = dict.fromkeys(step.attachments)
        for key in step.attachment_steps:
            source = by_id.get(key)
            if key not in step.depends_on or not source or source.status != "completed":
                raise PlanError("不能转发未完成或非直接依赖步骤的附件。")
            selected.update(dict.fromkeys(source.result_attachments))
        if len(selected) > MAX_ATTACHMENTS:
            raise PlanError(f"单份分工只能转发 {MAX_ATTACHMENTS} 份附件，请减少附件来源。")
        return list(selected)

    def interrupt(self) -> None:
        self.phase = "interrupted"
        for step in self.steps:
            if step.status not in FINISHED:
                step.status = "interrupted"
