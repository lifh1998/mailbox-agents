"""船厂写工具的审批前置条件，数据与业务规则由同一个 MCP 服务提供。"""

import json
import logging

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import MCPTool, ToolBase, ToolChunk, ToolResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from core.contracts.outcomes import CONFIRMED_FAILURE, Finding, Observation, OperationState, Target

STATUS = "mcp__shipyard__get_material_status"
PREFLIGHT_DENIAL = "预检未提交审批，未写入。"


class ReservationTarget(BaseModel):
    """一项预留总量的完整授权范围。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, str_strip_whitespace=True, str_min_length=1)
    work_order_id: str
    material_code: str
    quantity: int = Field(gt=0)
    unit: str

    @field_validator("work_order_id", "material_code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        """分工、批次去重和工具回执沿用同一个 MCP 资源标识。"""
        return value.strip().upper()

    @classmethod
    def parse_target(cls, target: Target | None) -> "ReservationTarget | None":
        try:
            return cls.model_validate(target)
        except ValidationError:
            return None

    def matches(self, arguments: dict) -> bool:
        if not isinstance(arguments, dict) or "unit" in arguments:
            return False
        return self.parse_target({**arguments, "unit": self.unit}) == self

    def compare(self, line: dict) -> Finding | None:
        if line.get("unit") != self.unit:
            return None
        reserved = line.get("reserved")
        limit = line.get("max_reservable_total")
        if type(reserved) is not int or type(limit) is not int or not 0 <= reserved <= limit:
            return None
        current = f"{self.work_order_id} 的 {self.material_code} 已预留 {reserved} {self.unit}。"
        if self.quantity == reserved:
            return Finding(status="no_change", result=current + "与目标相同，本次未变更。")
        if self.quantity > limit:
            return Finding(
                status="blocked",
                result=current + f"目标 {self.quantity} {self.unit} 超过当前上限 {limit} {self.unit}，未提交审批。",
            )
        return None


class ReservationReceipt(BaseModel):
    """只采纳来自本次调用、资源一致的结构化回执。无法解析时保留未知状态。"""

    model_config = ConfigDict(strict=True, frozen=True)
    ok: bool
    work_order_id: str | None = None
    material: dict | None = None
    reason: str | None = None
    changed: bool | None = None

    @classmethod
    def from_tool(
        cls, response: ToolChunk | ToolResponse, arguments: dict, goal: ReservationTarget | None,
    ) -> "ReservationReceipt | None":
        # MCPTool.call() 的末块仍标为 RUNNING，SDK 合并为 ToolResponse 后才标为 SUCCESS。
        if isinstance(response, ToolChunk) and not response.is_last:
            return None
        if response.state not in (ToolResultState.SUCCESS, ToolResultState.RUNNING):
            return None
        if len(response.content) != 1 or not isinstance(response.content[0], TextBlock):
            return None
        try:
            receipt = cls.model_validate_json(response.content[0].text)
        except ValidationError:
            return None
        order = ReservationTarget.normalize_code(arguments["work_order_id"])
        code = ReservationTarget.normalize_code(arguments["material_code"])
        if receipt.work_order_id is not None and receipt.work_order_id != order:
            return None
        if receipt.material is not None:
            if receipt.material.get("material_code") != code:
                return None
            if goal and receipt.material.get("unit") != goal.unit:
                return None
        if not receipt.ok:
            # 业务拒绝允许省略资源快照，但必须给出原因。
            return receipt if receipt.reason and receipt.reason.strip() else None
        if receipt.work_order_id != order or not receipt.material or receipt.changed is None:
            return None
        if type(receipt.material.get("reserved")) is not int:
            return None
        return receipt


def describe_reservation(target: Target | None, state: OperationState, output: str) -> str:
    """仅展示核准的目标字段。变更后的实际数量必须取自对应的写入回执。"""
    goal = ReservationTarget.parse_target(target)
    if not goal:
        return "预留结果"
    label = f"预留结果 · {goal.work_order_id} / {goal.material_code}，目标 {goal.quantity} {goal.unit}"
    if state == "not_submitted":
        reason = output[len(PREFLIGHT_DENIAL):].strip() if output.startswith(PREFLIGHT_DENIAL) else ""
        return f"{label}，{reason.rstrip('。')}" if reason else label
    if state not in {"succeeded", "failed"} or not output:
        return label
    try:
        receipt = ReservationReceipt.model_validate_json(output)
    except ValidationError:
        return label
    if receipt.work_order_id not in (None, goal.work_order_id):
        return label
    if state == "failed" and not receipt.ok and receipt.reason:
        return f"{label}，{receipt.reason.strip().rstrip('。')}"
    line = receipt.material
    if (state == "succeeded" and receipt.ok and receipt.work_order_id == goal.work_order_id
            and line and line.get("material_code") == goal.material_code
            and type(line.get("reserved")) is int and line.get("unit") == goal.unit):
        return f"{label}，实际已预留 {line['reserved']} {goal.unit}"
    return label


def verify_reservation(target: Target, observation: Observation) -> Finding | None:
    goal = ReservationTarget.parse_target(target)
    if observation.name != STATUS or goal is None:
        return None
    try:
        data = json.loads(observation.output)
    except json.JSONDecodeError:
        return None
    order = observation.arguments.get("work_order_id")
    if (not isinstance(data, dict) or data.get("ok") is not True
            or data.get("work_order_id") != goal.work_order_id
            or not isinstance(order, str) or goal.normalize_code(order) != goal.work_order_id
            or not isinstance(data.get("materials"), list)):
        return None
    matching = [item for item in data["materials"]
                if isinstance(item, dict) and item.get("material_code") == goal.material_code]
    return goal.compare(matching[0]) if len(matching) == 1 else None


class ReservationTool(ToolBase):
    """只有确实可执行、会变更库存的调用才进入 AgentScope 审批。"""

    is_mcp = True
    is_read_only = False
    is_concurrency_safe = False

    def __init__(self, write: MCPTool, preflight: MCPTool, target: ReservationTarget | tuple[ReservationTarget, ...] | None = None):
        super().__init__()
        self._targets = (target,) if isinstance(target, ReservationTarget) else tuple(target or ())
        self._write = write
        self._preflight = preflight
        self.name = write.name
        self.mcp_name = write.mcp_name
        self.description = write.description
        self.input_schema = write.input_schema

    async def check_permissions(self, tool_input=None, context=None) -> PermissionDecision:
        if tool_input is None:  # 不含实参的权限查询
            return await self._write.check_permissions()
        goal = next((t for t in self._targets if t.matches(tool_input)), None)
        if self._targets and not goal:
            return PermissionDecision(behavior=PermissionBehavior.DENY, message=PREFLIGHT_DENIAL + "参数与分工目标不符。")
        try:
            response = await self._preflight.call(**tool_input)
            result = ReservationReceipt.from_tool(response, tool_input, goal)
            if not result:
                reason = "预检回执与请求不符或缺少必要字段。"
            elif not result.ok:
                reason = result.reason
            elif result.changed:
                return PermissionDecision(behavior=PermissionBehavior.ASK, message="预检通过，需用户批准。")
            else:
                proof = goal.compare(result.material) if goal else None
                if proof and proof.status == "no_change":
                    finding = Finding(status=proof.status, result=PREFLIGHT_DENIAL + proof.result)
                    return PermissionDecision(behavior=PermissionBehavior.DENY, message=finding.model_dump_json())
                reason = "当前已达到目标总量，无需变更。" if not goal else "无法确认目标已满足。"
        except Exception as exc:
            # 预检异常必须阻止审批。不要把连接参数或服务端堆栈传给模型。
            logging.getLogger(__name__).warning("预留预检失败 %s", type(exc).__name__)
            reason = "暂时无法核实预留条件。"
        return PermissionDecision(
            behavior=PermissionBehavior.DENY,
            message=PREFLIGHT_DENIAL + reason,
        )

    async def call(self, **kwargs):
        goal = next((t for t in self._targets if t.matches(kwargs)), None)
        if self._targets and not goal:
            raise PermissionError("只能执行本次分工指定的预留目标。")
        # 库存可能在审批期间发生变化。只接受已核实的实际数量或明确业务拒绝。
        raw = await self._write.call(**kwargs)
        result = ReservationReceipt.from_tool(raw, kwargs, goal)
        if result and result.ok and result.material["reserved"] == kwargs["quantity"]:
            return raw
        return raw.model_copy(update={
            "state": ToolResultState.ERROR,
            "metadata": {**raw.metadata, CONFIRMED_FAILURE: result is not None and not result.ok},
        })
