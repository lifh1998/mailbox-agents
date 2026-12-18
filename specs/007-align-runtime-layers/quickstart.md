# 分层验收

在项目根目录使用已安装 requirements.txt 的 Python 3.11 虚拟环境。

```powershell
.venv/Scripts/python.exe -B -m unittest tests.test_architecture tests.test_runtime_contracts
.venv/Scripts/python.exe -B -m unittest discover -s tests
```

单独的分层测试检查模块引用、后台替换、提交后唤醒与资源释放。全量验证使用本地 MCP 与脚本模型，可额外设置 TEST_REDIS_URL。启动后检查首页、团队、会话与任务接口。旧数据验证使用临时副本。

## 2026-12-15 验收记录

- 110 项本地回归中，109 项通过，1 项因未配置真实 Redis 跳过。使用脚本模型和本地 MCP，未调用真实模型评分。
- [分层测试](../../tests/test_architecture.py) 通过。会话用例在独立进程中可单独导入。替身运行时通过第二个数据库连接验证提交后才唤醒。查询、审批、澄清、取消、拒绝、并发与恢复另由回归用例覆盖。
- [驱动契约测试](../../tests/test_runtime_contracts.py) 通过。另用本机 fakeredis 模拟服务单独执行 Redis 双客户端用例，事件跟播、断点回放和调度唤醒通过。Windows 测试环境为模拟服务启用了非阻塞套接字。真实 Redis 尚未验证。
- 两个旧测试库的只读备份分别包含 3 个会话、8 个根任务、274 条事件和 2 个会话、4 个根任务、130 条事件。新驱动打开临时副本后，核对根任务标识、状态及分页事件总数，均一致。
- [船厂 HTTP 测试](../../tests/test_shipyard.py) 使用 FastAPI TestClient、单独的本地 MCP 进程和临时库。首页、静态资源、两个动态成员、示例、会话和任务接口通过，离开生命周期后关闭模型客户端。未重启已有 8010 实例。
- [README](../../README.md) 示例完成装配验证，文档链接、源文件编译和评估脚本导入已检查。需要启动独立实例时可在空闲端口执行 `.venv/Scripts/python.exe -B main.py --port 8011`，用环境变量 `TEAM_DB` 指定独立库。

## 2026-12-15 会话内核与应用服务拆分复验

本次进一步拆分了原 FR08 中的团队装配职责。团队定义及独立运行入口归 [TeamApp](../../core/team/app.py)，通用会话控制归 [core/session](../../core/session/)。[bootstrap](../../bootstrap/application.py) 管理应用生命周期，外层 [service](../../service/) 保留聊天、任务和订阅三个用例。旧的顶层导入仍可使用。

- 使用上述全量命令运行 129 项测试，128 项通过。未设置 `TEST_REDIS_URL`，真实 Redis 联测跳过。同一用例改用两个连接到同一 fakeredis 实例的客户端验证，事件回放和唤醒正常。
- 新增断言覆盖独立运行团队并恢复澄清、导入隔离、断线清理和游标重放、推送失败后唤醒与同一请求重试，以及成员启动失败后关闭模型和数据库。
- 通过新的 `ChatService` 和 `TaskService` 读取两个旧测试库的临时副本。逐项核对 4 个会话、9 个根任务的标识与状态，按每页 7 条核对 243 条历史事件的所属任务和序号。
- 用脚本模型执行 [独立运行示例](../../docs/development.md#在脚本中直接运行团队) 和评测脚本的澄清恢复流程。未调用付费模型，未重启已有实例。
