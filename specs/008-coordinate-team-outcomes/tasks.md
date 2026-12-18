# Tasks · 分工进度与审批结果一致性

## Phase 1 · Setup

- [X] T001 核对 .specify/feature.json、specs/008-coordinate-team-outcomes/spec.md、.gitignore 及现有分层约束。

## Phase 2 · Foundational

- [X] T002 编写 tests/test_coordination.py 和 tests/test_operation_batch.py 的失败用例，以两项分工的真实时序为依据。
- [X] T003 在 core/outcomes.py 和 core/mailbox/coordination.py 建立 data-model.md 的 ExecutionOutcome.state、ExecutionOutcome.detail、ExecutionContext.assignments，测试合并来信、旧任务和审批恢复。

## Phase 3 · US1 · 有限、可继续的分工 (P1)

- [X] T004 [US1] 在 core/team/routing.py、core/mailbox/tools.py 和 core/adapters/sqlite/storage.py 保存 data-model.md 的 Assignment.assignment_no、Assignment.review_required、Assignment.target，校验重复分工与新任务。
- [X] T005 [US1] 在 core/team/leader.py、core/team/routing.py、core/team/AGENT.md 接入分工快照和纯操作收尾，保留提问和显式后续工作。

## Phase 4 · US2 · 审批和执行事实 (P1)

- [X] T006 [US2] 在 core/mailbox/evidence.py、core/mailbox/tools.py、core/team/member.py 以工具回执和决定生成正式回信，隔离冲突原文。
- [X] T007 [P] [US2] 在 shipyard/reservation.py 和 shipyard/team.py 实现受限的操作说明。
- [X] T008 [P] [US2] 在 core/planning/routing.py 汇总正式结果并保留计划依赖与跳过行为。
- [X] T009 [US2] 在 tests/test_member_delivery.py、tests/test_runner.py、tests/test_operation_batch.py 核对正式回信、诊断记录和跨模式验收。

## Phase 5 · Polish

- [X] T010 运行 specs/008-coordinate-team-outcomes/quickstart.md 验收及全量本地测试，在 README.md 和本目录记录结论。

## Dependencies & Execution Order

T001 → T002 → T003 → US1 → US2 → T010。US1 最小验证为分工视图、策略和模拟回信收尾。US2 验证完整的两项操作及审批描述。

## Parallel Examples

US1 可独立运行视图和投信测试。US2 在 T006 后可并行完成船厂展示和计划接入。共用测试文件按顺序维护。

## Implementation Strategy

先以脚本模型固定冲突和重复请求，再执行本地集成及全量回归。旧回信和存量数据库不回写。
