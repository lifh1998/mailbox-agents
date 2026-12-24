"""从单个根任务的持久化执行项投影分工。没有独立的可变进度表。"""

from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256

from core.contracts.jobs import TERMINAL, Job, JobConflict
from core.contracts.outcomes import LABELS, ExecutionOutcome, Target

MAX_REACT_ASSIGNMENTS = 12


@dataclass(frozen=True)
class AssignmentState:
    member: str
    number: int | str | None
    target: Target | None
    review_required: bool
    query_key: str | None
    status: str
    outcome: ExecutionOutcome | None
    outcomes: tuple[ExecutionOutcome, ...] = ()
    targets: tuple[Target, ...] = ()
    waiting_for: tuple[str, ...] = ()
    reply_seq: int | None = None

    @property
    def label(self) -> str:
        return f"{self.member} #{self.number}" if self.number is not None else self.member


@dataclass(frozen=True)
class ExecutionContext:
    assignments: tuple[AssignmentState, ...]

    @classmethod
    def from_jobs(cls, job: Job, family: Iterable[Job]) -> "ExecutionContext":
        children = [child for child in family if child.root_job_id == job.root_job_id]
        tasks = [child for child in children if child.is_member and child.kind == "inbox"]
        # 审批续接与原分工共用 reply_id，同一专家可能有多项审批。
        original = {(t.actor_session_key, t.reply_id): t.job_id for t in tasks if t.reply_id}
        owners = {
            c.job_id: original.get((c.actor_session_key, c.reply_id))
            for c in children if c.kind == "decision" and c.reply_id
        }
        reports = {}
        helpers: dict[str, list[str]] = {}
        for child in children:
            if child.is_assistance and child.status not in TERMINAL and child.identity:
                helpers.setdefault(child.payload["requester_job_id"], []).append(child.identity.name)
            if child.is_member or child.kind != "inbox" or not child.input_bound:
                continue
            data = child.payload
            source = data.get("source_job_id")
            reports[owners.get(source, source)] = child

        assignments = []
        for task in tasks:
            data = task.payload
            received = reports.get(task.job_id)
            reply = received.payload if received else {}
            report = reply.get("report") or {}
            evidence = report.get("outcome")
            outcome = ExecutionOutcome.model_validate(evidence) if evidence else None
            status = (reply.get("resolution") or {}).get("status") or reply.get("report_kind")
            if not status:
                status = {
                    "waiting_approval": "approval", "failed": "failed", "interrupted": "interrupted",
                    "cancelled": "cancelled", "waiting_assistance": "assistance",
                }.get(task.status, "pending")
            assignments.append(AssignmentState(
                member=task.member_name, number=data.get("step_id") or data.get("assignment_no"),
                target=data.get("target"), review_required=data.get("review_required", False),
                query_key=data.get("query_key"), status=outcome.status if outcome else status, outcome=outcome,
                outcomes=tuple(ExecutionOutcome.model_validate(o) for o in report.get("outcomes", [])),
                targets=tuple(data.get("targets", ())),
                waiting_for=tuple(helpers.get(task.job_id, ())),
                reply_seq=received.inbox_seq if received else None,
            ))
        return cls(tuple(assignments))

    def prompt(self) -> str:
        labels = {**LABELS, "pending": "待回信", "approval": "等待审批", "question": "待补充信息",
                  "result": "已交付", "interrupted": "已中断", "cancelled": "已取消", "assistance": "等待只读协助"}
        rows = []
        for assignment in self.assignments:
            label = labels.get(assignment.status, "需核实")
            if assignment.status == "assistance" and assignment.waiting_for:
                label = f"等待{'、'.join(assignment.waiting_for)}的只读协助"
            rows.append(f"{assignment.label} · {label}")
        return "本次分工进度（只含已接收的交付）\n" + "\n".join(rows) if rows else ""

    def receipt(self) -> str | None:
        """纯操作批次交付在流式推理之前完成。提问、混合任务、显式后续工作保留决策权。"""
        lines = []
        waiting = []
        for item in self.assignments:
            if item.number is None or item.review_required:
                return None
            if item.outcome:
                lines.append(f"{item.label} · {item.outcome.render()}")
            elif item.outcomes:
                lines.extend(f"{item.label} · {outcome.render()}" for outcome in item.outcomes)
            elif (item.target or item.targets) and item.status in {"pending", "approval", "assistance"}:
                waiting.append(item.label)
            else:
                return None
        if not lines:
            return None
        if waiting:
            lines.append("正在等待" + "、".join(waiting) + "的回信。")
        return "\n".join(lines)


@dataclass(frozen=True)
class DelegationPolicy:
    """分工编号负责投递幂等。这里额外判断同一根任务内已有的工作。"""

    context: ExecutionContext

    @staticmethod
    def require_capacity(issued: int, requested: int = 1) -> None:
        """按根任务累计已投递分工。回信、审批续接和同一投递的重放不新增分工。"""
        if requested and issued + requested > MAX_REACT_ASSIGNMENTS:
            raise JobConflict(
                f"本次请求的分工上限为 {MAX_REACT_ASSIGNMENTS} 项，已投递 {issued} 项。"
                "本批未投递，请核对执行记录并缩小任务范围。"
            )

    @staticmethod
    def query_key(brief: str, attachments: list[str] | None = None) -> str:
        # 空附件沿用历史键。相同问题引用不同快照时应分别执行，附件顺序不改变授权集合。
        query = " ".join(brief.split())
        if attachments:
            query = "\0".join(("with-attachments", *sorted(attachments), query))
        return sha256(query.encode()).hexdigest()

    def allows(self, member: str, target: Target | None, brief: str, attachments: list[str] | None = None) -> bool:
        key = self.query_key(brief, attachments) if not target else None
        for previous in reversed(self.context.assignments):
            if previous.member != member:
                continue
            same = target in (previous.target, *previous.targets) if target else previous.query_key == key
            if same:
                if previous.status in {"need_information", "question"}:
                    return True
                if target or previous.reply_seq is None:
                    return False
                # 并行分工的派发先后不能证明结果先后。只比较已签收回信的持久序号。
                return any(
                    item.reply_seq is not None and item.reply_seq > previous.reply_seq
                    and any(o and o.state == "succeeded" for o in (item.outcome, *item.outcomes))
                    for item in self.context.assignments
                )
        return True
