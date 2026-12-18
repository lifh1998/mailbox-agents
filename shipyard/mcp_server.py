"""船厂演示数据与操作。启动后从静态数据初始化，不连接业务数据库。"""

from dataclasses import asdict, dataclass
from threading import RLock

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import StrictInt


@dataclass(frozen=True)
class WorkOrder:
    id: str
    project: str
    outfit: str
    stage: str
    completed_steps: int
    total_steps: int
    next_step: str
    production_blocker: str | None = None


ORDERS = {
    order.id: order for order in (
        WorkOrder("WO-2401", "H2601 船体", "B21 分段", "切割及坡口准备", 3, 5, "构件组立",
                  "仍需确认坡口尺寸并完成质检签字"),
        WorkOrder("WO-2402", "H2601 船体", "C12 分段", "构件组立", 2, 6, "定位焊接"),
        WorkOrder("WO-2403", "H2602 船体", "E03 分段", "待排产", 0, 4, "放样与切割"),
    )
}

MATERIALS = {
    "PLATE-08": ("8 mm AH36 船用钢板", "块", 32),
    "PROFILE-12": ("球扁钢 HP120", "根", 58),
    "WIRE-12": ("1.2 mm 药芯焊丝", "盘", 16),
}

REQUIREMENTS = {
    "WO-2401": {"PLATE-08": 36, "PROFILE-12": 20},
    "WO-2402": {"PLATE-08": 12, "WIRE-12": 10},
    "WO-2403": {"PROFILE-12": 42, "WIRE-12": 15},
}

_reservations: dict[tuple[str, str], int] = {("WO-2402", "PLATE-08"): 4}
_lock = RLock()
server = MCPServer("shipyard-demo")
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


def _not_found(work_order_id: str) -> dict:
    return {"ok": False, "work_order_id": work_order_id, "reason": "工单不存在。可查询工单列表核对编号。"}


def _material_line(work_order_id: str, material_code: str) -> dict:
    name, unit, quantity = MATERIALS[material_code]
    reserved = _reservations.get((work_order_id, material_code), 0)
    available = quantity - sum(count for (_, code), count in _reservations.items() if code == material_code)
    required = REQUIREMENTS[work_order_id][material_code]
    return {
        "material_code": material_code, "name": name, "unit": unit,
        "required": required, "stock_total": quantity, "available": available, "reserved": reserved,
        "max_reservable_total": min(required, reserved + available),
        "shortage": max(0, required - reserved - available),
    }


@server.tool(annotations=READ_ONLY)
def list_work_orders() -> dict:
    """列出船厂样例工单、项目和分段，帮助用户确认工单号。"""
    return {
        "ok": True,
        "work_orders": [
            {"work_order_id": order.id, "project": order.project, "outfit": order.outfit}
            for order in ORDERS.values()
        ],
    }


@server.tool(annotations=READ_ONLY)
def get_work_order(work_order_id: str) -> dict:
    """按工单号查询当前工序、已完成工序数、下一道工序及生产阻塞因素。"""
    work_order_id = work_order_id.strip().upper()
    if work_order_id not in ORDERS:
        return _not_found(work_order_id)
    return {"ok": True, "work_order": asdict(ORDERS[work_order_id])}


@server.tool(annotations=READ_ONLY)
def get_material_status(work_order_id: str) -> dict:
    """查询工单物料需求、当前预留、可用库存、缺口和当前可设置的预留总量上限 max_reservable_total。"""
    work_order_id = work_order_id.strip().upper()
    if work_order_id not in REQUIREMENTS:
        return _not_found(work_order_id)
    with _lock:
        lines = [_material_line(work_order_id, code) for code in REQUIREMENTS[work_order_id]]
    return {"ok": True, "work_order_id": work_order_id, "materials": lines}


def _check_reservation(work_order_id: str, material_code: str, quantity: int) -> dict:
    """调用方持有库存锁。预检和提交共用同一套约束。"""
    if work_order_id not in REQUIREMENTS:
        return _not_found(work_order_id)
    if material_code not in REQUIREMENTS[work_order_id]:
        return {"ok": False, "reason": "该物料不在工单的用料清单中。"}
    line = _material_line(work_order_id, material_code)
    if type(quantity) is not int or quantity <= 0:
        return {"ok": False, "reason": "预留总量必须是正整数，不支持撤销预留。", "material": line}
    if quantity > line["required"]:
        return {"ok": False, "reason": f"目标总量超过需求量 {line['required']}{line['unit']}。", "material": line}
    if quantity > line["max_reservable_total"]:
        return {"ok": False, "reason": f"库存不足，预留总量上限为 {line['max_reservable_total']}{line['unit']}。", "material": line}
    return {"ok": True, "work_order_id": work_order_id, "changed": line["reserved"] != quantity, "material": line}


@server.tool(annotations=READ_ONLY)
def check_reservation(work_order_id: str, material_code: str, quantity: StrictInt) -> dict:
    """只读预检预留目标，返回当前物料快照及是否需要变更。"""
    with _lock:
        return _check_reservation(work_order_id.strip().upper(), material_code.strip().upper(), quantity)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True, destructiveHint=False))
def reserve_material(work_order_id: str, material_code: str, quantity: StrictInt) -> dict:
    """经审批按原指令创建或覆盖预留，quantity 是用户要求的正整数总量，允许上调和下调。上限为 max_reservable_total，不可清零。"""
    work_order_id = work_order_id.strip().upper()
    material_code = material_code.strip().upper()
    with _lock:
        result = _check_reservation(work_order_id, material_code, quantity)
        if not result["ok"] or not result["changed"]:
            return result
        _reservations[(work_order_id, material_code)] = quantity
        return {**result, "material": _material_line(work_order_id, material_code)}


if __name__ == "__main__":
    server.run(transport="stdio")
