# 船厂 MCP 工具

- list_work_orders 返回示例工单索引。
- get_work_order 接受 work_order_id，返回工单和工序。
- get_material_status 接受 work_order_id，返回该工单 BOM、各物料可用库存和当前预留。
- reserve_material 接受 work_order_id、material_code 和 quantity，设置目标预留。输入无效、不足或工单不允许预留时返回错误。

Mailbox Agents 的 HTTP 接口继续提供会话、事件、审批与用户回答。GET /api/team 增加可选的业务示例信息，用于首页展示。
