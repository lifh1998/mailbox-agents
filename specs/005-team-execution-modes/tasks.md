# Tasks: 单会话单任务与执行模式

## Phase 1: Setup
- [X] T001 核对 specs/005-team-execution-modes/contracts/http.md 并补齐 .gitignore

## Phase 2: Foundational
- [X] T002 定义 core/schemas.py、core/runtime/storage.py 的模式与任务接口

## Phase 3: US1 单会话互斥 (P1)
独立验收为双连接同时发送、同请求重试及模式切换。
- [X] T003 [US1] 在 tests/test_multiworker.py、tests/test_jobs.py 增补竞争与旧语义回归测试
- [X] T004 [US1] 在 core/runtime/sqlite_storage.py 实现根任务互斥、旧队列领取和幂等
- [X] T005 [US1] 在 service/service.py、api/routes.py、api/deps.py 暴露模式与会话状态
- [X] T006 [US1] 在 web/index.html、web/app.js、web/styles.css 添加模式选择和防重复提交

## Phase 4: US2 计划执行与恢复 (P1)
独立验收为模拟模型校验计划依赖、并行、澄清与恢复。
- [X] T007 [US2] 在 tests/test_modes.py 增加计划、审批和恢复用例
- [X] T008 [US2] 在 core/planning/domain.py 封装 DAG、评估、拒绝和有界调整
- [X] T009 [US2] 在 core/planning/routing.py、core/team/leader.py 实现阶段提示与模式选择
- [X] T010 [US2] 在 core/orchestration/runner.py、core/mailbox/tools.py、core/runtime/sqlite_storage.py 原子衔接计划、信件、结算与恢复
- [X] T011 [US2] 在 web/app.js 展示步骤和任务状态

## Phase 5: US3 历史记录 (P2)
独立验收为跨轮重载并按任务查看成员工具和回信。
- [X] T012 [US3] 在 tests/test_modes.py 测试事件隔离和重放
- [X] T013 [US3] 在 core/runtime/history.py、service/view.py、api/routes.py 实现可见事件采集与查询
- [X] T014 [US3] 在 web/history.js、web/index.html、web/styles.css 添加历史抽屉和可展开回信

## Phase 6: Polish
- [X] T015 执行 tests/ 回归和浏览器检查，更新 README.md 与 specs/005-team-execution-modes/quickstart.md

## Dependencies & Execution Order
先完成基础与 US1，再接入计划和日志，最后回归。每个故事先写测试，再实现并验证。US1 的视图与数据库测试、US2 的领域模型与 UI、US3 的组件与采集可分别并行。优先交付互斥能力。
