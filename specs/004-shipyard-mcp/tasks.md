# Tasks: 船厂工单与备料

## Phase 1 Setup

- [x] T001 核对 specs/004-shipyard-mcp/plan.md 和 contracts/shipyard.md。

## Phase 2 Foundational

- [x] T002 迁移会话受理和 Team 装配到 service/，扁平化项目根目录并清理旧包。

## Phase 3 US1 查询工单与备料

- [x] T003 [US1] 在 shipyard/mcp_server.py 建立 WorkOrder、MaterialRequirement 与 Stock，并提供读工具。
- [x] T004 [US1] 在 shipyard/team.py 和 roles/ 注册两个专家 Agent 及各自 MCP 工具。

## Phase 4 US2 预留物料

- [x] T005 [US2] 在 shipyard/mcp_server.py 实现 Reservation.work_order_id、Reservation.material_code 和 Reservation.quantity 的写入校验和幂等。
- [x] T006 [US2] 在 shipyard/team.py 实际注册写工具的审批与预览。

## Phase 5 US3 页面与装配

- [x] T007 [US3] 更新 api/routes.py、main.py 和 web/，保留通用入口并加载默认船厂示例。
- [x] T008 [US3] 更新 README.md，说明内存数据和部署边界。

## Phase 6 Verification

- [x] T009 在 tests/test_shipyard.py 验证 MCP 查询、同意、拒绝、库存约束与重启，执行 quickstart 中的回归和接口检查。

## Dependencies & Execution Order

T001 → T002 → T003–T006 → T007–T008 → T009。
