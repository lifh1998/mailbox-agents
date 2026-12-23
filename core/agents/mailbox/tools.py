"""协调员分工和专家回信，共用事务化投递。"""

import json

from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.agents.messages import digest
from core.domain.artifacts import MAX_ATTACHMENTS, ArtifactError, AttachmentId, validate_attachments
from core.domain.assistance import ASK_REQUESTER_TOOL
from core.domain.coordination import DelegationPolicy, ExecutionContext
from core.domain.identity import member_key
from core.domain.jobs import Job
from core.domain.operations import OperationBatch, OperationScope
from core.domain.outcomes import DeliveryStatus, MemberReport, OutcomeDescription, Resolution, Target, Verifier
from core.ports.bus import EventPublisher
from core.ports.storage import MailboxStore
from core.ports.work import conversation_transaction, run_storage

from .evidence import DeliveryVerifier

ASK_TOOL = "ask_expert"


def report_key(job: Job) -> str:
    return f"report:{job.job_id}"


def assignment_key(to: str, assignment_no: int) -> str:
    return f"assign:{to}" if assignment_no == 1 else f"assign-next:{assignment_no}:{to}"


def attachment_options(values: list[str] | None) -> dict[str, list[str]]:
    """无附件沿用旧驱动的投信签名。有附件时由驱动在写事务中校验权限。"""
    ids = validate_attachments(values)
    return {"attachments": ids} if ids else {}


def require_deliveries(store: MailboxStore, job: Job, keys: set[str]) -> None:
    """在发布进度和完成执行项前，以本次投递回执核验整批分工。"""
    if any(not store.has_delivery(job, key) for key in keys):
        raise RuntimeError("未确认全部分工投递成功，请检查本轮执行记录。")


async def _sent_event(bus: EventPublisher, job: Job, to: str, brief: str) -> None:
    await bus.emit("mail", {
        "kind": "sent", "to": to, "brief": digest(brief),
        "job_id": job.job_id, "root_job_id": job.root_job_id,
    }, turn_id=job.turn_id)


def mailbox_tools(
    store: MailboxStore,
    bus: EventPublisher,
    job: Job,
    leader_name: str,
    member_names: list[str],
) -> list[FunctionTool]:
    """协调员的发信工具，绑定当前根任务与团队名册。"""

    async def ask_expert(
        to: str, brief: str, assignment_no: int = 1, target: Target | None = None, review_required: bool = False,
        targets: list[Target] | None = None, attachments: list[str] | None = None,
    ) -> str:
        """分工。追加用新编号，重试沿用旧编号。target 和 targets 互斥。复核标记 review_required。attachments 填共享结果 ID。"""
        if to not in member_names:
            return f"「{to}」不在专家名册中。可选：{'、'.join(member_names)}。"
        if type(assignment_no) is not int or assignment_no < 1:
            return "分工编号 assignment_no 必须是正整数。本次未投递。"
        # 第一项沿用已有键，旧根任务恢复时仍能识别已经送达的首封分工信。
        scope = OperationScope(
            target=target, targets=targets or [], attachments=attachments if attachments is not None else [],
        )
        address = store.member_address(to)
        key = assignment_key(address, assignment_no)
        assignment = f"分工 #{assignment_no}"
        task = f"{assignment}：{brief}"
        hint = (
            f"{task}\n（完成后直接给出结论，系统会交给「{leader_name}」。"
            f"缺少关键信息时用 {ASK_REQUESTER_TOOL} 请求补充。）"
        )

        def deliver() -> str | None:
            with conversation_transaction(store, job.conversation_id):
                policy = DelegationPolicy(ExecutionContext.from_jobs(job, store.children(job)))
                if not all(policy.allows(to, goal, brief, scope.attachments) for goal in scope.goals or [None]):
                    return f"「{to}」的同一工作已有记录，本次未新增投递。请使用原分工进度与回信。"
                if not store.send_mail(
                    job, member_key(job.conversation_id, address), leader_name, hint, key,
                    target=scope.target, targets=scope.targets,
                    assignment_no=assignment_no, review_required=review_required,
                    query_key=None if scope.goals else policy.query_key(brief, scope.attachments),
                    **attachment_options(scope.attachments),
                ):
                    return f"「{to}」的{assignment}已有记录，本次未新增投递。请以已有任务和回信为准。"
            return None

        if skipped := await run_storage(store, deliver):
            return skipped
        await _sent_event(bus, job, to, task)
        return f"已投递给「{to}」的{assignment}，完成后会有回信。"

    return [
        FunctionTool(
            ask_expert,
            name=ASK_TOOL,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="信箱投递"),
        ),
    ]


class _Answer(BaseModel):
    """可选的结构化正文。交付凭据、目标角色及路由均由应用掌握。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    content: str
    status: DeliveryStatus = "completed"
    attachments: list[AttachmentId] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)

    @classmethod
    def parse(cls, text: str) -> "_Answer":
        text = text.strip()
        if not text:
            raise ValueError("专家未提供可交付的结论。")
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                raise ValueError("专家的结构化交付格式不完整。") from None
            # 业务 JSON 也常有 status 字段。只有明确提供内容或附件时才解析为交付协议。
            if isinstance(data, dict) and data.keys() & {"content", "attachments"}:
                try:
                    return cls.model_validate(data)
                except ValidationError:
                    raise ValueError("专家的交付字段或状态无效。") from None
        return cls(content=text)


class MemberMailbox:
    """正式分工的回信地址由投递关系确定。模型只获得提问工具。"""

    def __init__(
        self, store: MailboxStore, bus: EventPublisher, job: Job, leader_name: str, member_name: str, *,
        verifier: Verifier | None = None, read_only: frozenset[str] = frozenset(),
        approval_tools: frozenset[str] = frozenset(), describe_outcome: OutcomeDescription | None = None,
        batch: OperationBatch | None = None,
    ):
        self._store = store
        self._bus = bus
        self._job = job
        self._leader = leader_name
        self._member = member_name
        self._delivery = DeliveryVerifier(
            approval_tools, read_only, frozenset({ASK_REQUESTER_TOOL}), verifier, describe_outcome, batch,
        )

    @property
    def delivery_key(self) -> str:
        return report_key(self._job)

    def tools(self) -> list[FunctionTool]:
        return [FunctionTool(
            self.ask_requester, name=ASK_REQUESTER_TOOL,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="向分工发起者请求补充信息"),
        )]

    async def ask_requester(
        self, question: str, progress: str = "", attachments: list[str] | None = None,
    ) -> str:
        """仅缺少必要信息时向本次分工发起者提问。可附带进展和获准的结果 ID。"""
        await self._deliver(MemberReport.ask(question, progress), attachments)
        return f"已向「{self._leader}」请求补充信息。结束本轮，收到续件后继续。"

    async def report_to_requester(self, text: str) -> None:
        """仅运行时在正常收尾时调用。推理无法自行指定收件人或批准操作。"""
        try:
            answer = _Answer.parse(text)
            report = MemberReport.deliver(answer.content, answer.status)
        except ValueError as exc:
            invalid = exc
        else:
            try:
                await self._deliver(report, answer.attachments)
                return
            except ArtifactError as exc:
                if not answer.attachments:
                    raise
                invalid = exc
        # 参数校验和投信事务都可能拒绝附件。只允许重新核实的操作凭据单独交付。
        receipt = await self._delivery.operation_receipt(self._store, self._job)
        if not receipt:
            raise invalid
        await self._send(receipt, None, {})

    async def _deliver(self, report: MemberReport, attachments: list[str] | None) -> None:
        options = attachment_options(attachments)
        report, resolution = await self._delivery.assess_async(self._store, self._job, report)
        await self._send(report, resolution, options)

    async def _send(self, report: MemberReport, resolution: Resolution | None, options: dict[str, list[str]]) -> None:
        job = self._job
        content = report.render(resolution)
        if await run_storage(
            self._store, self._store.send_mail, job, job.conversation_id, self._member, content, self.delivery_key,
            final_delivery=True, report=report, resolution=resolution, **options,
        ):
            await _sent_event(self._bus, job, self._leader, content)
