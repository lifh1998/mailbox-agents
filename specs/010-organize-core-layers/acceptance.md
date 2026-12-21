# 010 模块与层级整理验收

2026-12-16 在项目 Python 3.11 虚拟环境完成。使用临时 SQLite 数据库、脚本模型和本地 MCP 子进程。未调用在线模型、重启已有服务或迁移应用数据库。

| 目标 | 验收结果 | 检查入口 |
|---|---|---|
| SC-001 依赖和独立导入 | 在新进程导入领域和协议、会话用例时均未加载 AgentScope、Web 宿主或数据库驱动。内核不会反向导入船厂、路由或应用服务。 | [分层测试](../../tests/test_architecture.py) |
| SC-002 执行行为 | 连续审批、旧卡重放、相反决定并发提交、取消、租约过期、重启和计划恢复通过。ReAct 和 Plan 下，同一成员的多项独立操作能保留一次分工和逐项审批。 | [交互](../../tests/test_interactions.py)、[批次](../../tests/test_operation_batch.py)、[模式](../../tests/test_modes.py)、[多进程](../../tests/test_multiworker.py) |
| SC-002 原子写入 | 在审批历史写入后注入异常，第二条连接读到原轮次、待处理交互和未写入决定的历史。相同请求再次提交返回同一轮次，实际写入一次，后续审批正常出现。 | [test_decision_and_job_requeue_roll_back_with_history](../../tests/test_interactions.py) |
| SC-003 接入路径 | 导入 82 个内核模块，检查内核和应用入口的 70 个显式导出。默认应用生成 10 条 OpenAPI 路径。在临时目录运行 README 的文档管理员示例，加载角色文件、调用 inspect_setting、回信并返回 private，任务成功。 | [目录与接入示例](../../README.md)、[导入约定](contracts/imports.md) |

## 回归命令

```powershell
.venv/Scripts/python.exe -B -X utf8 -m unittest discover -s tests
```

最终共 161 项，160 项通过，0 项失败，1 项跳过，用时 71.682 秒。与上一次分层前的 158 项相比，新增两项分层检查和一项事务回滚测试。未设置 `TEST_REDIS_URL`，沿用已有的跳过条件，未验证 Redis 双客户端回放和唤醒。Redis 导入兼容检查已通过。

## 维护导航

- [AgentRunner](../../core/runtime/runner.py) 管理执行入口、取消和异常收尾。[AgentTurn](../../core/runtime/turn.py) 管理单轮断点与结算。[TurnEvents](../../core/runtime/events.py) 管理执行活动、卡片和流式推送。
- [SQLiteStorage](https://github.com/lifh1998/mailbox-agents/blob/01b8ac498b8f20dd47a9a4e3f98b7e1bee8d15aa/core/adapters/sqlite/storage.py) 保留原有接口和事务边界。[JobAdmission](https://github.com/lifh1998/mailbox-agents/blob/01b8ac498b8f20dd47a9a4e3f98b7e1bee8d15aa/core/adapters/sqlite/admission.py) 负责受理和重放校验。[JobLifecycle](https://github.com/lifh1998/mailbox-agents/blob/01b8ac498b8f20dd47a9a4e3f98b7e1bee8d15aa/core/adapters/sqlite/lifecycle.py) 协调取消、恢复、成员清理和根任务结算。
- 内部模块路径已调整。公开导入、数据库字段、模型提示词和 HTTP 协议保持原有约定。
