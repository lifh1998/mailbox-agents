"""船厂专家与工具装配。业务状态只由本地 MCP 服务持有。"""

import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from agentscope.mcp import MCPClient, StdioMCPConfig
from agentscope.message import ToolCallBlock
from agentscope.tool import ToolBase

from core import AgentRole, CommunicationPolicy, MemberRegistration, Operation, Target, TeamApp

from .reservation import STATUS, ReservationTarget, ReservationTool, describe_reservation, verify_reservation

ROLES = Path(__file__).with_name("roles")
LIST = "mcp__shipyard__list_work_orders"
ORDER = "mcp__shipyard__get_work_order"
CHECK = "mcp__shipyard__check_reservation"
RESERVE = "mcp__shipyard__reserve_material"
EXAMPLES = (
    {"label": "检查开工条件", "text": "请分别核查 WO-2401 的工序进度和备料情况，能进入下一道工序吗？"},
    {"label": "专家协助", "text": "只委派生产调度员评估 WO-2401 开工条件。请让它通过 request_assistance 向物料管理员补查备料缺口，合并后回信。只读查询。"},
    {"label": "预留钢板", "text": "请将工单 WO-2401 的 PLATE-08 钢板预留总量设为 10 块。"},
    {"label": "复查库存", "text": "请重新查询 WO-2401 的物料预留、可用库存与缺口。"},
)


def reservation_operation(target: Target) -> Operation:
    goal = ReservationTarget.model_validate(target)
    return Operation(RESERVE, goal.model_dump(exclude={"unit"}), (goal.work_order_id, goal.material_code))


def approval_preview(calls: list[ToolCallBlock]) -> list[str]:
    previews = []
    for call in calls:
        if call.name == RESERVE:
            try:
                params = json.loads(call.input)
                previews.append(
                    f"工单 {params['work_order_id']}\n物料 {params['material_code']}\n"
                    f"目标预留总量 {params['quantity']}（覆盖原预留，仅本次运行有效）"
                )
                continue
            except (KeyError, TypeError, ValueError):
                pass
        previews.append(f"{call.name} {call.input}")
    return previews


@asynccontextmanager
async def load_members() -> AsyncIterator[tuple[MemberRegistration, ...]]:
    client = MCPClient(
        name="shipyard", is_stateful=True, trust_annotations=True,
        mcp_config=StdioMCPConfig(
            command=sys.executable, args=["-B", "-m", "shipyard.mcp_server"],
        ),
    )
    await client.connect()
    try:
        tools = {tool.name: tool for tool in await client.list_tools()}
        for name in (LIST, ORDER, STATUS, CHECK, RESERVE):
            if name not in tools or tools[name].is_read_only != (name != RESERVE):
                raise RuntimeError(f"船厂 MCP 工具缺失或读写权限异常，无法注册 {name}")
        def material_tools(store, job) -> tuple[ToolBase, ...]:
            # 无执行项时供本地工具测试和评估读取目录。旧审批仍按已保存的调用恢复。
            goal = ReservationTarget.parse_target(job.payload.get("target")) if job else None
            if job and job.payload.get("targets"):
                goal = tuple(ReservationTarget.model_validate(t) for t in job.payload["targets"])
            if job and job.kind != "decision" and not goal:
                return (tools[STATUS],)
            return tools[STATUS], ReservationTool(tools[RESERVE], tools[CHECK], goal)

        yield (
            MemberRegistration(
                AgentRole("production", "生产调度员", ROLES / "production.md"),
                tools=lambda store, job: (tools[LIST], tools[ORDER]),
                retryable=True, assistance_tools=frozenset({LIST, ORDER}),
            ),
            MemberRegistration(
                AgentRole("material", "物料管理员", ROLES / "material.md"),
                tools=material_tools, assistance_tools=frozenset({STATUS}),
                verify=verify_reservation,
                describe_outcome=describe_reservation,
                batch_operation=reservation_operation,
                approval_tools=frozenset({RESERVE}),
                approval_descriptions={RESERVE: "设置该工单的物料预留总量，影响其他工单可用的库存。"},
            ),
        )
    finally:
        await client.close()


shipyard = TeamApp(
    communication=CommunicationPolicy(mode="controlled", routes={"production": ["material"]}),
    load_members=load_members, approval_preview=approval_preview, examples=EXAMPLES, single_process=True,
)
