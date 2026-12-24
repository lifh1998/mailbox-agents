"""分工里的操作范围和专家提供的调用映射。领域层不依赖具体模型或工具实现。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, Field, model_validator

from core.contracts.outcomes import Target
from core.features.workspace.models import MAX_ATTACHMENTS, AttachmentId, validate_attachments

MAX_TARGETS = 12


class OperationScope(BaseModel):
    """查询保留空范围。单目标兼容原协议，多目标只适用于同一专家的独立操作。"""

    target: Target | None = Field(default=None, description="单项操作的完整核验字段。只读查询省略。")
    targets: list[Target] = Field(default_factory=list, max_length=MAX_TARGETS, description=(
        "同一专家支持批量操作时，多个独立目标按用户顺序放入一份分工，每项单独审批。与 target 互斥。"
    ))

    separate_delivery: bool = Field(default=False, description="仅用户明确要求单独委派或逐份交付时为 true。分别审批无需拆分。")
    review_required: bool = Field(default=False, description="结果会决定后续行动或用户要求独立复核、分析时为 true。")
    attachments: list[AttachmentId] = Field(
        default_factory=list, max_length=MAX_ATTACHMENTS,
        description="明确分享给收件专家的可访问结果 ID。只有需要原始快照时才填写。",
    )

    @model_validator(mode="after")
    def check_scope(self):
        validate_attachments(self.attachments)
        if self.targets and self.separate_delivery:
            raise ValueError("要求独立交付时请分别填写单项分工。")
        if self.target is not None and self.targets:
            raise ValueError("单目标和多目标不能同时指定。")
        if any(not t for t in self.targets):
            raise ValueError("操作目标不能为空。")
        if len(self.targets) == 1:
            self.target, self.targets = self.targets[0], []
        if any(goal in self.targets[:i] for i, goal in enumerate(self.targets)):
            raise ValueError("同一分工内不能重复操作目标。")
        return self

    @property
    def goals(self) -> list[Target]:
        return self.targets or ([self.target] if self.target else [])


@dataclass(frozen=True)
class BatchPolicy:
    """只合并同一专家、同类目标、无需分别交付的独立初始工作。"""

    members: frozenset[str] = frozenset()

    def combine(self, recipients: set[str], work: Sequence[OperationScope]) -> list[Target]:
        if not 2 <= len(work) <= MAX_TARGETS or len(recipients) != 1 or not recipients <= self.members:
            return []
        # 附件的授权范围与原分工绑定，不能在合并时丢弃或扩散。
        if any(item.review_required or item.separate_delivery or item.attachments or not item.target for item in work):
            return []
        targets = [item.target for item in work if item.target]
        if any(goal.keys() != targets[0].keys() for goal in targets):
            return []
        return targets


@dataclass(frozen=True)
class Operation:
    """业务指定可执行工具、实际参数和资源身份。一个资源在一次委派中只处理一次。"""

    name: str
    arguments: dict
    resource: tuple[str, ...]


OperationFactory = Callable[[Target], Operation]


@dataclass(frozen=True)
class BatchItem:
    target: Target
    operation: Operation
    call_id: str


@dataclass(frozen=True)
class OperationBatch:
    items: tuple[BatchItem, ...]

    @classmethod
    def build(cls, job_id: str, targets: list[Target], factory: OperationFactory | None,
              allowed: frozenset[str]) -> "OperationBatch":
        if not factory:
            raise ValueError("此专家未声明多目标操作能力。")
        items = []
        resources = set()
        for index, target in enumerate(targets):
            operation = factory(target)
            if operation.name not in allowed or operation.resource in resources:
                raise ValueError("批次包含重复资源或未授权的工具。")
            resources.add(operation.resource)
            call_id = uuid5(NAMESPACE_URL, f"{job_id}/operations/{index}").hex
            items.append(BatchItem(target, operation, call_id))
        return cls(tuple(items))
