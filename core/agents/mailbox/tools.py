"""协调员分工和专家回信，共用事务化投递。"""

from collections.abc import Awaitable, Callable

from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

from core.agents.messages import digest
from core.domain.artifacts import validate_attachments
from core.domain.coordination import DelegationPolicy, ExecutionContext
from core.domain.identity import member_key
from core.domain.jobs import Job
from core.domain.operations import OperationBatch, OperationScope
from core.domain.outcomes import DeliveryStatus, MemberReport, OutcomeDescription, Target, Verifier
from core.ports.bus import EventPublisher
from core.ports.storage import MailboxStore

from .evidence import DeliveryVerifier

ASK_TOOL = "ask_expert"
REPORT_TOOL = "report_to_leader"
ASK_LEADER_TOOL = "ask_leader"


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
    wake: Callable[[], Awaitable[None]],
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
            f"{task}\n（完成后用 {REPORT_TOOL} 汇报给「{leader_name}」。"
            f"缺少关键信息时用 {ASK_LEADER_TOOL} 请求补充。）"
        )
        with store.transaction():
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
        await _sent_event(bus, job, to, task)
        await wake()
        return f"已投递给「{to}」的{assignment}，完成后会有回信。"

    return [
        FunctionTool(
            ask_expert,
            name=ASK_TOOL,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="信箱投递"),
        ),
    ]


def member_tools(
    store: MailboxStore,
    bus: EventPublisher,
    wake: Callable[[], Awaitable[None]],
    job: Job,
    leader_name: str,
    member_name: str,
    *,
    verifier: Verifier | None = None,
    read_only: frozenset[str] = frozenset(),
    approval_tools: frozenset[str] = frozenset(),
    describe_outcome: OutcomeDescription | None = None,
    batch: OperationBatch | None = None,
) -> list[FunctionTool]:
    """专家的交差工具：汇报即投信，不等待协调员是否正在忙。"""

    delivery = DeliveryVerifier(
        approval_tools, read_only, frozenset({REPORT_TOOL, ASK_LEADER_TOOL}), verifier, describe_outcome, batch,
    )

    async def deliver(report: MemberReport, attachments: list[str] | None) -> None:
        options = attachment_options(attachments)
        report, resolution = await delivery.assess_async(store, job, report)
        content = report.render(resolution)
        if store.send_mail(job, job.conversation_id, member_name, content, report_key(job),
                           final_delivery=True, report=report, resolution=resolution, **options):
            await _sent_event(bus, job, leader_name, content)
            await wake()

    async def report_to_leader(
        content: str, status: DeliveryStatus = "completed", attachments: list[str] | None = None,
    ) -> str:
        """交付结论。completed 完成，no_change 已满足，blocked 条件受阻，failed 执行失败。可用 attachments 附带结果 ID。"""
        await deliver(MemberReport.deliver(content, status), attachments)
        return f"已汇报给「{leader_name}」，你的任务已完成，可以结束本轮。"

    async def ask_leader(question: str, progress: str = "", attachments: list[str] | None = None) -> str:
        """仅询问推进工作必需的缺失信息。可用 attachments 附带结果 ID。目标达成时用 report_to_leader。"""
        await deliver(MemberReport.ask(question, progress), attachments)
        return f"已向「{leader_name}」请求补充信息。结束本轮，收到续件后继续分工。"

    return [
        FunctionTool(
            report_to_leader,
            name=REPORT_TOOL,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="信箱汇报"),
        ),
        FunctionTool(
            ask_leader,
            name=ASK_LEADER_TOOL,
            permission=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="向 Leader 请求补充信息"),
        ),
    ]
