# 006 任务 · 团队协作与结果核验

## 第一阶段 · 准备
- [X] T001 核查现有 core/runtime/sqlite_storage.py、AgentScope 版本和 tests 的基线约束。

## 第二阶段 · 基础
- [X] T002 在 tests/test_outcomes.py 先验证不可信输入与状态边界，再定义 core/outcomes.py 中的回信与核验对象。见 data-model.md 的 MemberReport.status、MemberReport.content、Resolution.status、Resolution.result、Resolution.call_id。

## 第三阶段 · US1 目标核验（P1，最小可交付范围）
独立验收需覆盖同值、不同值及被拒绝的调用。
- [X] T003 [P] [US1] 在 tests/test_outcomes.py 复现同目标提问、依赖受阻、拒绝和错误证据。
- [X] T004 [US1] 在 core/mailbox/tools.py、core/team/member.py 和 core/team/routing.py 传递结构化分工和统一回信。见 data-model.md 的 Assignment.target。
- [X] T005 [US1] 在 core/planning/domain.py、core/planning/routing.py、core/runtime/plans.py 和 core/runtime/sqlite_storage.py 实现核实后解决、依赖隔离及兼容。见 data-model.md 的 StepSpec.target、Step.outcome、Step.resolution。
- [X] T006 [P] [US1] 在 shipyard/reservation.py 与 shipyard/team.py 注册事实核验，更新 shipyard/roles/material.md，验证两种模式。

## 第四阶段 · US2 独立推理和接入（P1）
独立验收需覆盖并发隔离与第二种业务。
- [X] T007 [P] [US2] 在 tests/test_builtin_agents.py 验证推理上下文隔离、权限边界和接入生命周期。
- [X] T008 [US2] 在 core/orchestration/model_calls.py、core/orchestration/approval.py 和各决策调用点使用一次性 Agent，适配 tests/model_fixtures.py。
- [X] T009 [P] [US2] 在 service/team.py、api/routes.py、shipyard/team.py 和 main.py 提供并使用 TeamApp，保留旧入口。

## 第五阶段 · US3 恢复与展示（P2）
独立验收需能按日志追溯原信与实际结论并重启。
- [X] T010 [US3] 在 tests/test_outcomes.py 验证投递去重、重启恢复、旧信与旧计划读取。
- [X] T011 [P] [US3] 在 service/service.py、web/history.js 和 web/modes.js 呈现结果与核验，精简进度快照。

## 第六阶段 · 验收
- [X] T012 更新 README.md，执行 tests 与隔离的 tests/evals 代表性场景，将结果记录在 specs/006-team-outcomes/quickstart.md。

## 依赖和策略

T001 → T002 → US1 → US2 → US3 → T012。每组先写测试再实现，验证后交付。US1 的 T006 可与 T005 并行，US2 的 T008 和 T009 可并行，US3 的 T010 和 T011 可并行。
