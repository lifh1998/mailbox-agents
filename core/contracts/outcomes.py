"""专家交付的公共协议。业务核验只能解释事实，不能批准或执行操作。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from .identity import Identifier

Target = Annotated[dict[str, str | int | float | bool], Field(max_length=16)]
DeliveryStatus = Literal["completed", "no_change", "blocked", "failed"]
ReportStatus = Literal[DeliveryStatus, "need_information", "rejected"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_DELIVERY = TypeAdapter(DeliveryStatus)
LABELS = {
    "completed": "已完成", "no_change": "目标已满足，无需变更",
    "need_information": "待补充信息", "rejected": "用户已拒绝",
    "blocked": "条件不满足", "failed": "执行失败",
}


@dataclass(frozen=True)
class Observation:
    """已配对的本次工具输入与返回值。"""

    name: str
    arguments: dict
    output: str


class Finding(BaseModel):
    """业务核验策略可返回的结论，不允许声明某次写入已成功。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    status: Literal["no_change", "blocked", "failed"]
    result: Text


Verifier = Callable[[Target, Observation], Finding | None]


class Resolution(Finding):
    """引用由运行时绑定，模型无法指定。"""

    call_id: Identifier


# 受信工具明确核实业务失败时标记该回执。通信错误没有这个标识。
CONFIRMED_FAILURE = "team.confirmed_failure"
OperationState = Literal[
    "not_submitted", "rejected", "succeeded", "failed", "unconfirmed", "no_change", "missing_evidence",
]
OutcomeDescription = Callable[[Target | None, OperationState, str], str]


class ExecutionOutcome(BaseModel):
    """只由审批记录和本次调用回执产生。detail 由业务提供，不能设置状态。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    state: OperationState
    detail: str = ""

    @property
    def status(self) -> ReportStatus:
        if self.state in {"not_submitted", "missing_evidence"}:
            return "blocked"
        if self.state == "no_change":
            return "no_change"
        if self.state == "rejected":
            return "rejected"
        return "completed" if self.state == "succeeded" else "failed"

    def render(self) -> str:
        message = {
            "missing_evidence": "缺少本次操作回执或目标核验依据，无法确认完成。",
            "no_change": "目标已满足，无需变更，未提交审批。",
            "not_submitted": "预检未通过，未提交审批，操作未执行。",
            "rejected": "用户已拒绝本次调用，操作未执行。",
            "succeeded": "用户已同意本次调用，工具执行成功。",
            "failed": "用户已同意本次调用，工具执行失败。请核对实际状态。",
            "unconfirmed": "用户已同意本次调用，执行结果尚未确认。",
        }[self.state]
        return f"{self.detail}。{message}" if self.detail else message


class MemberReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    status: ReportStatus
    content: Text
    outcome: ExecutionOutcome | None = None
    outcomes: tuple[ExecutionOutcome, ...] = ()

    @classmethod
    def deliver(cls, content: str, status: DeliveryStatus = "completed") -> "MemberReport":
        return cls(status=_DELIVERY.validate_python(status), content=content)

    @classmethod
    def ask(cls, question: str, progress: str = "") -> "MemberReport":
        text = question.strip()
        if text and progress.strip():
            text += f"\n已完成的工作。{progress.strip()}"
        return cls(status="need_information", content=text)

    @classmethod
    def from_outcome(cls, outcome: ExecutionOutcome) -> "MemberReport":
        return cls(status=outcome.status, content=outcome.render(), outcome=outcome)

    @classmethod
    def from_outcomes(cls, outcomes: list[ExecutionOutcome]) -> "MemberReport":
        if len(outcomes) == 1:
            return cls.from_outcome(outcomes[0])
        if not outcomes:
            raise ValueError("没有可交付的操作结果。")
        statuses = {item.status for item in outcomes}
        success = "no_change" if statuses == {"no_change"} else "completed"
        overall = next((s for s in ("failed", "rejected", "blocked") if s in statuses), success)
        lines = [f"{index}. {item.render()}" for index, item in enumerate(outcomes, 1)]
        return cls(status=overall, content="\n".join(lines), outcomes=tuple(outcomes))

    def with_decision(self, actor: str, approved: bool) -> "MemberReport":
        """兼容仅持有决定的调用方。没有回执不能宣称操作成功。"""
        return self.from_outcome(ExecutionOutcome(state="unconfirmed" if approved else "rejected", detail=actor))

    def render(self, resolution: Resolution | None = None) -> str:
        if resolution:
            return f"已核验，{LABELS[resolution.status]}。{resolution.result}"
        if self.outcome or self.outcomes or self.status == "completed":
            return self.content
        return f"{LABELS[self.status]}。{self.content}"
