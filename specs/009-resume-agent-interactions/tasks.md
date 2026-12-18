# Tasks · 009
## Phase 1 Setup
- [X] T001 以 specs/009-resume-agent-interactions/contracts/interactions.md 和 tests/test_jobs.py 核对旧兼容入口
## Phase 2 Foundation
- [X] T002 在 tests/test_interactions.py 定义工作切换与原子恢复断言
- [X] T003 在 core/runtime/interactions.py、core/adapters/sqlite/interactions.py、database.py 实现 data-model.md 约定的 Interaction.kind、status、唯一约束和迁移
## Phase 3 US1 连续交互 P1
- [X] T004 [US1] 在 tests/test_interactions.py、tests/test_jobs.py 验证多次暂停、四种组合和连续澄清
- [X] T005 [US1] 在 core/orchestration/runner.py、core/session/interaction.py、core/adapters/sqlite/storage.py 实现按调用恢复
- [X] T006 [P] [US1] 在 web/app.js、core/schemas.py、core/session/events.py 绑定卡片与请求
## Phase 4 US2 可靠性 P1
- [X] T007 [US2] 在 tests/test_interactions.py 检查重启、竞争、取消，在 core/adapters/sqlite/jobs.py、core/runtime/base.py 落实 Job.turn_id 和重试隔离
## Phase 5 US3 一次委派 P1
- [X] T008 [US3] 在 tests/test_operation_batch.py 验证两种模式一份委派和真实 MCP 结果
- [X] T009 [US3] 在 core/mailbox、core/team、core/planning、shipyard 实现多目标和逐项交付，保留单目标
## Phase 6 Polish
- [X] T010 全量回归，更新 README.md 及 specs/009-resume-agent-interactions/acceptance.md
## Dependencies & Execution Order
T001 → T002 → T003 → US1 → US2、US3 → T010。US1 可单独验收连续交互，US2 单独验证故障，US3 通过 MCP 验证。
## Parallel Example
协议确定后 T006 与 T005 可以独立进行。US2 与 US3 测试可分别使用独立临时库。
## Implementation Strategy
先验证失败，再按工作、交互、成员交付分层实现，逐步回归。
