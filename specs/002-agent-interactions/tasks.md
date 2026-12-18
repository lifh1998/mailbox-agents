# Tasks: 主动澄清与审批说明

## Phase 1 Setup

- [X] T001 核对 requirements.txt 和 specs/002-agent-interactions/contracts/interactions.md 的版本与接口。

## Phase 2 Foundational

- [X] T002 在 study_assistant/schemas.py 定义 data-model.md 中 Clarification.question、Clarification.options、Answer.kind、Answer.value、ApprovalCopy.title 和 ApprovalCopy.summary。

## Phase 3 US1 主动澄清 (P1)

独立验收连续问答、重启、过期与取消。

- [X] T003 [US1] 在 tests/test_jobs.py 增加等待、回答与恢复回归用例。
- [X] T004 [P] [US1] 在 study_assistant/tools/ask_user.py 实现外部工具并在 study_assistant/team/agents/coordinator_agent.py 注册。
- [X] T005 [P] [US1] 按 data-model.md 的 Job.status 扩展 study_assistant/runtime/sqlite_storage.py 的等待、恢复、幂等与取消。
- [X] T006 [US1] 在 study_assistant/orchestration/runner.py、study_assistant/service/service.py 和 study_assistant/api/routes.py 接入事件、快照与答案。
- [X] T007 [US1] 在 study_assistant/web/app.js 和 study_assistant/web/index.html 支持单选和自由输入。

## Phase 4 US2 审批说明 (P2)

独立验收生成与回退两种文案、原始参数与审批决定。

- [X] T008 [US2] 在 tests/test_jobs.py 覆盖说明生成、回退及持久化。
- [X] T009 [US2] 在 study_assistant/orchestration/approval.py 和 study_assistant/orchestration/runner.py 实现隔离生成及缓存。
- [X] T010 [US2] 在 study_assistant/web/app.js 和 study_assistant/web/index.html 展示审批说明。

## Phase 5 Polish

- [X] T011 更新 README.md，按 specs/002-agent-interactions/quickstart.md 验证两条链路。

## Dependencies & Execution Order

T001 → T002 → US1 → US2 → T011。先交付 US1，T004、T005 可并行。US2 的卡片样式可与文案生成并行，最终联调共用页面。
