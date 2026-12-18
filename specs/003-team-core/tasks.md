# Tasks: 通用 Team 框架

## Phase 1 Setup

- [x] T001 核对 specs/003-team-core/spec.md 和 contracts/team.md 的范围。

## Phase 2 Foundational

- [x] T002 将 Team、信箱、存储、审批和会话协议集中到 study_assistant/core/。
- [x] T003 删除原审批和结束兜底，核对 study_assistant/core/orchestration/runner.py 的恢复协议。

## Phase 3 US1 注册团队成员

- [x] T004 [US1] 在 study_assistant/core/team/roles.py 校验 AgentRole.role_id、AgentRole.name、AgentRole.prompt_path、MemberProfile.description 和 MemberProfile.prompt。
- [x] T005 [US1] 在 study_assistant/core/team/leader.py 固定内置 Leader 与通用 AGENT.md，在 study_assistant/core/team/member.py 统一成员装配。

## Phase 4 US2 协作、澄清和审批

- [x] T006 [US2] 在 study_assistant/core/mailbox/tools.py 区分结果回信与请求补充，保留 Job.root_job_id 并投递续件。
- [x] T007 [US2] 在 study_assistant/core/orchestration/runner.py 验证 PendingApproval.reply_id 与 Actor 恢复，覆盖结果回信。

## Phase 5 US3 中立入口

- [x] T008 [US3] 更新 study_assistant/api/routes.py 和 study_assistant/config.py，默认使用空业务 Team 和独立数据库。
- [x] T009 [US3] 更新 study_assistant/web/index.html 和 app.js，加载运行时成员名册。
- [x] T010 [US3] 将学习业务从应用移至 tests/support/study/ 并更新 README.md。

## Phase 6 Polish

- [x] T011 按 specs/003-team-core/quickstart.md 运行单测和接口验收，记录跳过的测试。

## Dependencies & Execution Order

T001 → T002–T003 → T004–T007 → T008–T010 → T011。

## 验收记录

- 43 项测试中 42 项通过，1 项 Redis 集成测试因未配置测试地址跳过。
- 本地服务以空成员 Team 启动，网页动态显示 Leader。用真实模型完成单次澄清并在原根任务继续。
- 已用文档成员验证真实工具申请与同角色恢复，并验证写入后尚未回信时的恢复。原学习数据库保留。
