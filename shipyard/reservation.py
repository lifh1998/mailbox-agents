"""船厂写工具的审批前置条件，数据与业务规则由同一个 MCP 服务提供。"""

import json
import logging

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import MCPTool, ToolBase
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.domain.outcomes import Finding, Observation, OperationState, Target

STATUS = "mcp__shipyard__get_material_status"
PREFLIGHT_DENIAL = "预检未提交审批，未写入。"


class ReservationTarget(BaseModel):
    """一项预留总量的完整授权范围。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, str_strip_whitespace=True, str_min_length=1)
    work_order_id: str
    material_code: str
    quantity: int = Field(gt=0)
    unit: str

    @classmethod
    def parse_target(cls, target: Target | None) -> "ReservationTarget | None":
        try:
            return cls.model_validate(target)
        except ValidationError:
            return None

    def matches(self, arguments: dict) -> bool:
        return type(arguments.get("quantity")) is int and arguments == self.model_dump(exclude={"unit"})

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


def describe_reservation(target: Target | None, state: OperationState, output: str) -> str:
    """仅展示核准的目标字段。变更后的实际数量必须取自对应的写入回执。"""
    goal = ReservationTarget.parse_target(target)
    if not goal:
        return "预留结果"
    label = f"预留结果 · {goal.work_order_id} / {goal.material_code}，目标 {goal.quantity} {goal.unit}"
    if state == "not_submitted":
        # 只展示本工具明确给出的预检原因。
        reason = output[len(PREFLIGHT_DENIAL):].strip() if output.startswith(PREFLIGHT_DENIAL) else ""
        return f"{label}，{reason.rstrip('。')}" if reason else label
    if state == "succeeded" and output:
        try:
            receipt = json.loads(output)
        except ValueError:
            return label
        if not isinstance(receipt, dict) or receipt.get("work_order_id") != goal.work_order_id:
            return label
        line = receipt.get("material")
        if (isinstance(line, dict) and line.get("material_code") == goal.material_code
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
    if (not isinstance(data, dict) or data.get("ok") is not True
            or data.get("work_order_id") != goal.work_order_id
            or observation.arguments.get("work_order_id") != goal.work_order_id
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
            result = json.loads(response.content[0].text)
            if goal and result.get("ok") is True and result["material"]["unit"] != goal.unit:
                return PermissionDecision(behavior=PermissionBehavior.DENY, message=PREFLIGHT_DENIAL + "目标单位不符。")
            if result.get("ok") is True and result.get("changed") is True:
                return PermissionDecision(behavior=PermissionBehavior.ASK, message="预检通过，需用户批准。")
            if result.get("ok") is True and result.get("changed") is False:
                reason = "当前已达到目标总量，无需变更。"
            else:
                reason = result.get("reason", "无法确认预留条件。")
        except Exception as exc:
            # 预检异常必须阻止审批。不要把连接参数或服务端堆栈传给模型。
            logging.getLogger(__name__).warning("预留预检失败 %s", type(exc).__name__)
            reason = "暂时无法核实预留条件。"
        return PermissionDecision(
            behavior=PermissionBehavior.DENY,
            message=PREFLIGHT_DENIAL + reason,
        )

    async def call(self, **kwargs):
        if self._targets and not any(t.matches(kwargs) for t in self._targets):
            raise PermissionError("只能执行本次分工指定的预留目标。")
        # 等待审批期间库存可能变化。MCP 正常响应也可能明确拒绝这次写入。
        receipt = await self._write.call(**kwargs)
        first = receipt.content[0] if receipt.content else None
        try:
            data = json.loads(first.text) if isinstance(first, TextBlock) else None
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict) or data.get("ok") is not True:
            return receipt.model_copy(update={"state": ToolResultState.ERROR})
        return receipt
