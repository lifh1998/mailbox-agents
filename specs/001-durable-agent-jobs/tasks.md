# 实施任务

依据 [规范](spec.md)、[计划](plan.md)、[数据模型](data-model.md) 与 [契约](contracts/jobs-http-sse.md)。

## 准备与基础

- [X] T001 核对工具链、功能目录和中断验收场景，建立 `tests/test_jobs.py` 的临时库用例。
- [X] T002 在 `study_assistant/runtime/store.py` 迁移、读写和约束 [jobs 字段](data-model.md#jobs) 与 [inbox 归属](data-model.md#现有表)。

## US1 已受理的请求可恢复

- [X] T003 [US1] 在 `service/service.py`、`api/routes.py`、`schemas.py` 接入事务受理、请求去重、状态查询和可重复的审批决定。
- [X] T004 [US1] 在 `orchestration/dispatch.py` 恢复排队与中断任务，使用稳定任务标识并按角色串行。

## US2 团队交接可靠

- [X] T005 [US2] 在 `mailbox/` 与 `runtime/store.py` 原子登记投递、快照及收信确认，并隔离不同根任务的上下文和回信。
- [X] T006 [US2] 在 `agents/`、`tools/plans.py` 与 `service/service.py` 汇总整组状态，并按原审批标识对账已提交计划。

## US3 按范围取消

- [X] T007 [US3] 在 `runtime/store.py`、`orchestration/dispatch.py`、`service/service.py` 和 `api/routes.py` 持久化单项与根组取消，清理等待审批的断点。

## US4 页面重连

- [X] T008 [US4] 在 `runtime/bus.py`、`api/deps.py` 和 `api/routes.py` 支持带进程实例的 SSE 游标与快照对账。
- [X] T009 [US4] 在 `web/app.js` 和 `web/index.html` 展示根任务状态与停止入口，并在断线后重建控件。

## 联合验收

- [X] T010 在 `tests/test_jobs.py` 验证临时库重启、交接、审批、取消、旧数据库和会话隔离，在 `quickstart.md` 验收 SSE 和实际 MCP 路径。

## 依赖与验收顺序

T001 → T002 → US1 → US2 → US3 与 US4 → T010。底座完成后，SSE 协议和信箱事务可分别验证。先验收单轮请求恢复，再验收团队交接及审批，最后覆盖取消与断线。

## US5 复用执行流程并收紧业务定制

- [X] T011 [US5] 在 `tests/test_runner.py` 补充非学习场景的角色、工具与审批验收。
- [X] T012 [US5] 定义 AgentRole、AgentTeam，整理学习团队名册和独立的系统提示词文件。
- [X] T013 [US5] 在 `runtime/store.py` 与 `tools/plan_store.py` 分离任务快照存储和学习计划存储。
- [X] T014 [US5] 在 `orchestration/runner.py`、`service/service.py` 提取执行、审批提交、结果对账和收尾，保留只读视图投影。
- [X] T015 [US5] 验证全部用例，并在 `README.md` 及本功能的设计资料中说明提示词、角色配置和执行边界。
- [X] T016 [US5] 将审批结果文案移到工具配置，验证同一角色的不同工具在恢复时使用各自的文案。
- [X] T017 [US5] 移除审批恢复文案配置，验证已执行的批准和已保存的拒绝可以更新任务终态并保留原会话快照。
- [X] T018 [US5] 将角色配置迁入 `team/agents/*_agent.py`，移除应用的离线剧本，使用测试模型验证恢复、取消及真实 MCP 交接。
- [X] T019 [US5] 由应用发现共享 MCP 工具，按角色声明装配，验证未选工具隔离和按角色判断重试。
- [X] T020 [US5] 将角色定义和会话键映射归入 `team/roles.py`，同步装配引用和代码导航。

## US6 审批失败与中断收尾

- [X] T021 [US6] 在 `tests/test_jobs.py` 覆盖写入失败与重试耗尽。
- [X] T022 [US6] 在执行器检查批准凭据，在存储中原子关闭终止审批。

## US7 多 worker 和 Redis

- [X] T023 [US7] 在运行存储和调度器实现短事务、角色认领、续租、恢复和跨进程停止。
- [X] T024 [US7] 在总线接口提供内存和 Redis 实现，更新事件游标处理及应用启动校验。
- [X] T025 [US7] 验收 SQLite 并发初始化与认领、过期执行权隔离、真实 Redis 回放及跨进程接管和取消。

## US8 通用会话服务

- [X] T026 [US8] 抽出 Storage 与 SQLiteStorage，按工具及角色配置装配 ConversationService。
- [X] T027 [US8] 更新 README 和验收指南，验证学习助手与另一套业务配置。
