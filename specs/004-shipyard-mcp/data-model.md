# 数据模型

- WorkOrder.id 是示例工单号。WorkOrder.stage 表示当前工序，WorkOrder.completed_steps 和 WorkOrder.total_steps 表示进度。
- MaterialRequirement.work_order_id 与 MaterialRequirement.material_code 对应工单的物料需求，MaterialRequirement.required 是正整数。
- Stock.quantity 是物料库存总量，Stock.available 是当前库存减去所有工单预留。
- Reservation 以 Reservation.work_order_id 和 Reservation.material_code 为键。Reservation.quantity 是目标预留总量，执行时应大于零且不高于工单需求。改变预留时考虑原预留释放的份额。
- PendingApproval 由实际的 MCP 写调用产生。业务数据源在 MCP 内存，与历史任务快照分开。
