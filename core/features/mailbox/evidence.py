"""从当前执行项已提交的工具回执中建立核验依据。"""

import json
from dataclasses import dataclass

from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock, ToolResultState
from agentscope.state import AgentState
from pydantic import ValidationError

from core.contracts.checkpoints import StateReader
from core.contracts.interactions import InteractionReader
from core.contracts.jobs import Job
from core.contracts.outcomes import (
    CONFIRMED_FAILURE,
    ExecutionOutcome,
    Finding,
    MemberReport,
    Observation,
    OperationState,
    OutcomeDescription,
    Resolution,
    Target,
    Verifier,
)
from core.contracts.tools import MEMORY_TOOLS
from core.features.assistance.models import ASSIST_TOOL
from core.features.workspace.models import ArtifactError
from core.features.workspace.results import RESULT_REF, RESULT_TOOLS
from core.features.workspace.service import WORKSPACE_TOOLS
from core.sdk.state import JOB_METADATA, ROOT_METADATA

from .operations import OperationBatch
from .ports import MailboxStore


@dataclass(frozen=True)
class _ReceiptSnapshot:
    """仅供本次核验的副本。补回的原文不会进入下一次模型调用或写回检查点。"""

    state: AgentState
    interactions: InteractionReader

    @classmethod
    async def restore(
        cls, store: MailboxStore, job: Job, approvals: frozenset[str], verify_read: bool,
    ) -> "_ReceiptSnapshot":
        state = store.load(job.actor_session_key)
        context = list(state.context)
        for index, msg in enumerate(context):
            if msg.metadata.get(JOB_METADATA) != job.job_id or msg.metadata.get(ROOT_METADATA) != job.root_job_id:
                continue
            blocks = list(msg.content)
            for i, block in enumerate(blocks):
                if not isinstance(block, ToolResultBlock) or RESULT_REF not in block.metadata:
                    continue
                if block.name not in approvals and not verify_read:
                    continue
                result_id = block.metadata[RESULT_REF]
                original = await store.artifacts.evidence(job, result_id, msg.id, block.id, block.name)
                metadata = {k: v for k, v in block.metadata.items() if k != RESULT_REF}
                blocks[i] = block.model_copy(update={"output": original, "metadata": metadata})
            context[index] = msg.model_copy(update={"content": blocks})
        return cls(state.model_copy(update={"context": context}), store.interactions)

    def load(self, session_id: str) -> AgentState:
        if self.state.session_id != session_id:
            raise ArtifactError("核验角色与原始调用不一致。")
        return self.state


@dataclass(frozen=True)
class DeliveryVerifier:
    """信箱只投递经本次分工验收的报告。审批、预检和只读核验优先于模型自述。"""

    approval_tools: frozenset[str]
    read_only: frozenset[str]
    mail_tools: frozenset[str]
    verifier: Verifier | None
    describe: OutcomeDescription | None
    batch: OperationBatch | None

    async def operation_receipt(self, store: MailboxStore, job: Job) -> MemberReport | None:
        """模型没有有效正文时，只有可验证的本次操作回执能独立交付。"""
        if not self.approval_tools and not self.batch:
            return None
        snapshot = await _ReceiptSnapshot.restore(store, job, self.approval_tools, verify_read=False)
        return operation_report(snapshot, job, self.approval_tools, self.describe, self.batch)

    async def assess_async(
        self, store: MailboxStore, job: Job, report: MemberReport,
    ) -> tuple[MemberReport, Resolution | None]:
        """核验读取原调用结果。查询页和回信附件不能充当原始业务凭据。"""
        if not (self.approval_tools or self.verifier or self.batch):
            return self.assess(store, job, report)
        verify_read = self.verifier is not None and job.payload.get("target") is not None
        try:
            snapshot = await _ReceiptSnapshot.restore(store, job, self.approval_tools, verify_read)
        except ArtifactError:
            missing = ExecutionOutcome(state="missing_evidence", detail="原始回执不可用")
            return MemberReport.from_outcome(missing), None
        return self.assess(snapshot, job, report)

    def assess(
        self, store: MailboxStore | _ReceiptSnapshot, job: Job, report: MemberReport,
    ) -> tuple[MemberReport, Resolution | None]:
        observed = operation_report(store, job, self.approval_tools, self.describe, self.batch)
        if observed:
            return observed, None
        proof = verify_report(store, job, report, self.verifier, self.read_only, self.mail_tools)
        target = job.payload.get("target")
        # 目标由分工声明。即使当前角色没有装配写工具，也不能仅凭模型文字确认目标已达成。
        if target is not None and not proof and report.status in {"completed", "no_change"}:
            detail = self.describe(target, "missing_evidence", "") if self.describe else ""
            report = MemberReport.from_outcome(ExecutionOutcome(state="missing_evidence", detail=detail))
        return report, proof


def _output(result: ToolResultBlock) -> str:
    if RESULT_REF in result.metadata:
        raise ArtifactError("核验前必须先读取原始回执。")
    if isinstance(result.output, str):
        return result.output
    return "\n".join(b.text for b in result.output if isinstance(b, TextBlock))


def preflight_outcome(
    result: ToolResultBlock, target: Target | None, describe: OutcomeDescription | None,
) -> ExecutionOutcome:
    """仅解码工具在权限检查中返回的结构化结论。普通拒绝和历史文本一律不放行。"""
    output = _output(result)
    state: OperationState = "not_submitted"
    try:
        finding = Finding.model_validate_json(output)
    except ValidationError:
        pass
    else:
        if finding.status == "no_change":
            state = "no_change"
    detail = describe(target, state, output) if describe else ""
    return ExecutionOutcome(state=state, detail=detail)


def operation_report(
    store: MailboxStore | _ReceiptSnapshot, job: Job, approval_tools: frozenset[str], describe: OutcomeDescription | None,
    batch: OperationBatch | None = None,
) -> MemberReport | None:
    """每个决定只认同一工作、同一回复、同一调用的执行凭据。"""
    if batch:
        return batch_report(store, job, batch, describe)
    if not job.resume_kind:
        outcome = operation_outcome(store, job, approval_tools, describe)
        return MemberReport.from_outcome(outcome) if outcome else None
    state = store.load(job.actor_session_key)
    outcomes = []
    for item in store.interactions.for_job(job.job_id):
        if (item.pause.kind != "approval" or not item.response
                or item.pause.name in WORKSPACE_TOOLS or item.pause.name in MEMORY_TOOLS):
            continue
        pause = item.pause
        results = [
            b for msg in state.context if msg.id == pause.reply_id
            and msg.metadata.get(ROOT_METADATA) == job.root_job_id and msg.metadata.get(JOB_METADATA) == job.job_id
            for b in msg.content if isinstance(b, ToolResultBlock) and b.id == pause.tool_call_id and b.name == pause.name
        ]
        result = results[0] if len(results) == 1 else None
        outcome = confirmed_outcome(item.response["approved"], result, job.payload.get("target"), describe)
        outcomes.append(outcome)
    return MemberReport.from_outcomes(outcomes) if outcomes else None


def batch_report(
    store: MailboxStore | _ReceiptSnapshot, job: Job, batch: OperationBatch, describe: OutcomeDescription | None,
) -> MemberReport:
    replies = [
        msg for msg in store.load(job.actor_session_key).context
        if msg.metadata.get(ROOT_METADATA) == job.root_job_id and msg.metadata.get(JOB_METADATA) == job.job_id
    ]
    approvals = {(r.pause.reply_id, r.pause.tool_call_id): r for r in store.interactions.for_job(job.job_id)
                 if r.response and r.pause.kind == "approval"}
    outcomes = []
    for item in batch.items:
        action = item.operation
        matches = [
            (msg.id, b) for msg in replies for b in msg.content
            if isinstance(b, ToolResultBlock) and b.id == item.call_id and b.name == action.name
        ]
        if len(matches) != 1:
            raise ValueError("缺少唯一的操作回执，无法交付。")
        reply_id, result = matches[0]
        decision = approvals.get((reply_id, item.call_id))
        if decision:
            if decision.pause.name != action.name or json.loads(decision.pause.arguments) != action.arguments:
                raise ValueError("审批与分工的操作目标不符。")
            outcomes.append(confirmed_outcome(decision.response["approved"], result, item.target, describe))
        elif result.state == ToolResultState.DENIED:
            outcomes.append(preflight_outcome(result, item.target, describe))
        else:
            raise ValueError("找不到该操作对应的审批记录。")
    return MemberReport.from_outcomes(outcomes)


def confirmed_outcome(
    approved: bool, result: ToolResultBlock | None, target: Target | None, describe: OutcomeDescription | None,
) -> ExecutionOutcome:
    status: OperationState = "unconfirmed"
    if not approved:
        status = "rejected"
    elif result and result.state == ToolResultState.SUCCESS:
        status = "succeeded"
    elif result and result.state == ToolResultState.ERROR and result.metadata.get(CONFIRMED_FAILURE) is True:
        status = "failed"
    detail = describe(target, status, _output(result) if result else "") if describe else ""
    return ExecutionOutcome(state=status, detail=detail)


def operation_outcome(
    store: StateReader, job: Job, approval_tools: frozenset[str], describe: OutcomeDescription | None = None,
) -> ExecutionOutcome | None:
    """在发信前核实决定及回执。拒绝的依据是用户决定，单独的 DENIED 只能证明调用被阻止。"""
    if job.kind != "decision" and not approval_tools:
        return None
    data = job.payload

    def outcome(state: OperationState, output: str = "") -> ExecutionOutcome:
        detail = describe(data.get("target"), state, output) if describe else ""
        return ExecutionOutcome(state=state, detail=detail)

    if job.kind == "decision" and not data["approved"]:
        return outcome("rejected")
    state = store.load(job.actor_session_key)
    if job.kind == "decision":
        # 写入成功、回信前退出时，补发回信会产生新的 reply_id。只认审批原回复。
        reply = next((m for m in state.context if m.id == job.reply_id and
                      m.metadata.get(ROOT_METADATA) == job.root_job_id), None)
    else:
        reply = state.get_reply_message()
    if not reply or reply.metadata.get(ROOT_METADATA) != job.root_job_id:
        return outcome("unconfirmed") if job.kind == "decision" else None
    receipts = [b for b in reply.content if isinstance(b, ToolResultBlock)]
    if job.kind == "inbox" and reply.metadata.get(JOB_METADATA) == job.job_id:
        guarded = [r for r in receipts if r.name in approval_tools]
        if guarded and all(r.state == ToolResultState.DENIED for r in guarded):
            return preflight_outcome(guarded[-1], data.get("target"), describe)
    if job.kind != "decision":
        return None
    requested = data.get("tool_calls") or {}
    if not requested or not job.reply_id:
        return outcome("unconfirmed")
    matched = [r for r in receipts if requested.get(r.id) == r.name]
    if len(matched) != len(requested) or {r.id for r in matched} != set(requested):
        return outcome("unconfirmed")
    if any(r.state == ToolResultState.ERROR for r in matched):
        return outcome("failed")
    if not all(r.state == ToolResultState.SUCCESS for r in matched):
        return outcome("unconfirmed")
    return outcome("succeeded", _output(matched[0]) if len(matched) == 1 else "")


def verify_report(
    store: StateReader, job: Job, report: MemberReport, verifier: Verifier | None,
    read_only: frozenset[str], mail_tools: frozenset[str],
) -> Resolution | None:
    target = job.payload.get("target")
    if (not verifier or not target or job.kind != "inbox"
            or report.status in {"failed", "blocked", "rejected"}):
        return None
    reply = store.load(job.actor_session_key).get_reply_message()
    if (not reply or reply.metadata.get(ROOT_METADATA) != job.root_job_id
            or reply.metadata.get(JOB_METADATA) != job.job_id):
        return None

    ignored = mail_tools | RESULT_TOOLS | WORKSPACE_TOOLS | MEMORY_TOOLS | {ASSIST_TOOL}
    calls = [b for b in reply.content if isinstance(b, ToolCallBlock) and b.name not in ignored]
    receipts = [b for b in reply.content if isinstance(b, ToolResultBlock) and b.name not in ignored]
    results = {b.id: b for b in receipts}
    # 只处理完整、纯查询的分工。遇到未完成的工具或任何写入都不推断结果。
    if (not calls or len({call.id for call in calls}) != len(calls)
            or len(receipts) != len(results) or len(results) != len(calls)):
        return None
    for call in calls:
        result = results.get(call.id)
        if (call.name not in read_only or not result or result.name != call.name
                or result.state != ToolResultState.SUCCESS):
            return None

    # 只使用最后一次读取，不回退到可能已经失效的旧值。
    last = calls[-1]
    try:
        arguments = json.loads(last.input)
    except (ValueError, TypeError):
        return None
    if not isinstance(arguments, dict):
        return None
    finding = verifier(target, Observation(last.name, arguments, _output(results[last.id])))
    if finding is None:
        return None
    return Resolution(status=finding.status, result=finding.result, call_id=last.id)
