# Tasks · 010
## Phase 1 Setup
- [X] T001 核对 specs/010-organize-core-layers/contracts/imports.md 与实际项目入口
## Phase 2 Foundation
- [X] T002 在 tests/test_architecture.py 增加规则层、协议层、运行和策略边界检查
## Phase 3 US1 P1 规则和接口
- [X] T003 [US1] 将工作、交互、计划与分工规则收至 core/domain/，移出 SDK 依赖
- [X] T004 [US1] 在 core/ports/ 集中会话、存储和消息协议，更新 core/session/ 和外层引用
## Phase 4 US2 P1 执行和持久化
- [X] T005 [US2] 将 SDK 能力整合到 core/agents/，将策略收归 core/team/strategies/
- [X] T006 [US2] 分离 core/runtime/runner.py、events.py 和 agents/configuration.py 的运行职责
- [X] T007 [P] [US2] 将 core/adapters/sqlite/storage.py 拆为事务门面、生命周期和独立仓库，复核取消与恢复
## Phase 5 US3 P2 公开使用
- [X] T008 [US3] 修正 core/__init__.py、core/runtime/__init__.py 的公开入口并执行 tests/test_architecture.py
- [X] T009 [US3] 更新 README.md 目录、示例和迁移指引，核对资源定位
## Phase 6 Polish
- [X] T010 执行 tests/ 全量测试，记录 specs/010-organize-core-layers/acceptance.md
## Dependencies & Execution Order
T001 → T002 → US1 → US2 → US3 → T010。US1 独立检查干净进程导入，US2 验证并发和执行，US3 验证公开接入。
## Parallel Example
公共接口确定后，执行器拆分与 SQLite 内部分层可独立处理。
## Implementation Strategy
先加入架构约束，再一次性迁移内部路径。按职责拆分后分阶段回归，不改变存储结构和运行实例。
