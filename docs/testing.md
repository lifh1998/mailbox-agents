# 测试与评估

[返回首页](../README.md) · [快速上手](getting-started.md) · [审批与恢复](interactions.md) · [开发与扩展](development.md)

## 本地回归

在仓库根目录安装 [requirements.txt](../requirements.txt) 后，使用虚拟环境的 Python 运行。测试使用 PostgreSQL、脚本模型和本地 MCP 子进程，不需要百炼密钥。先选择一种测试库配置。

- 已有独立测试库时，将 `TEST_POSTGRES_DSN` 设为专用 PostgreSQL 连接串，测试账号需要在该库创建和清理自己 schema 的权限。不要指向生产数据库。
- 本机没有 PostgreSQL 时，可在虚拟环境内执行 `python -m pip install pgserver==0.1.4`。不设置 `TEST_POSTGRES_DSN` 时，[测试夹具](../tests/support/postgres.py)会在临时目录中启动本地 PostgreSQL 进程。

两种方式都不会读取应用的 `TEAM_DATABASE_URL` 来选择测试库。夹具为每次运行生成随机前缀，用临时路径区分用例。同一用例重开相同路径时复用对应 schema，便于检查恢复。测试进程正常退出时仅清理本批登记的 schema。

```bash
python -B -X utf8 -m unittest discover -s tests
```

如需 Redis 双客户端的回放和唤醒验证，将 `TEST_REDIS_URL` 指向测试用 Redis。未设置时该测试跳过。运行 MCP 用例的环境需要允许启动本地子进程并通过标准输入输出通信。

| 修改内容 | 建议先运行 |
|---|---|
| 依赖边界、公开入口、资源释放 | `python -m unittest tests.test_architecture` |
| 接收消息、调度、租约与状态恢复 | `python -m unittest tests.test_jobs tests.test_runner tests.test_multiworker` |
| [受控专家协作与 PostgreSQL](../specs/016-expert-assistance/quickstart.md) | `python -m unittest discover -s tests -p "test_assistance*.py"` |
| 专家 Agent 的分工、回信和上下文隔离 | `python -m unittest tests.test_coordination tests.test_member_delivery tests.test_context` |
| 模式选择和计划步骤 | `python -m unittest tests.test_modes` |
| 重复审批、重启和批次写入 | `python -m unittest tests.test_interactions tests.test_operation_batch` |
| 船厂 MCP 工具和预留规则 | `python -m unittest tests.test_shipyard` |
| [大结果与附件](artifacts.md) | `python -m unittest tests.test_artifact_runtime tests.test_result_query tests.test_artifact_mail tests.test_artifact_store` |
| [文件工作空间](workspaces.md) | `python -m unittest tests.test_user_scope tests.test_workspace_api tests.test_workspace_storage tests.test_workspace_tools` |
| [Python 沙箱与 Plan 分析](sandbox.md) | `python -m unittest tests.test_sandbox tests.test_plan_workspace` |
| [长期记忆验收](../specs/015-team-memory/quickstart.md) | `python -m unittest discover -s tests -p "test_memory*.py"` |
| [协作可靠性与资源治理](../specs/014-harden-team-runtime/quickstart.md) | `python -m unittest tests.test_mail_readiness tests.test_file_approval_recovery tests.test_role_identity tests.test_sandbox_queue tests.test_session_window tests.test_workspace_storage tests.test_artifact_runtime` |

## 手工复现

[用户工作空间和沙箱验收](../specs/013-isolate-workspaces/quickstart.md)覆盖同名会话隔离、文件管理审批、配额回收、Plan 三阶段与真实 WASI 计算。运行真实计算测试需要另装 `requirements-sandbox.txt`，未安装时相关测试跳过。首次编译可能需要约一分钟。

本轮修复场景与测试映射见 [011 验收清单](../specs/011-harden-delivery/quickstart.md)。前端会话切换可单独运行 `node tests/session_switch.mjs`（Node.js 22.7+）。该用例在模拟 DOM 和网络中加载实际界面代码。

1. 按[上手示例](getting-started.md)先用 Plan 查询，再切换到 ReAct，核对当前会话保留的历史。
2. 发起两项独立预留，在第一张审批卡上选择拒绝。第二张出现后刷新页面，核对工单和数量再选择同意。预期一份分工、两项独立结果和一封专家回信。详见[连续审批](interactions.md#同一分工如何连续审批)。
3. 在一次长任务中关闭页面，用同一会话 ID 重开。核对任务状态、专家回信及历史日志。重启 MCP 会恢复初始库存，测试页面重连时保持服务进程运行。

聊天区可以展开专家回信。右上角的「执行日志」按历史任务和角色查看分工、专家原信、核验结论、可见输出、工具参数与返回、审批、恢复和结算。核验结论带有工具调用 ID。日志不采集模型思考块或系统提示。日志仅对常见凭证字段做掩码，数据库中的快照和工具数据仍可能包含敏感内容。旧任务没有采集到的事件无法补录。

## 在线评估

[DeepEval 评测说明](../tests/evals/README.md)提供隔离环境与复跑命令。该套件使用真实通义模型和独立 MCP 库存，会产生模型调用费用。评估数据集包含 22 组固定脚本，支持按故障类型选择子集。历史结论见[两轮回归](../tests/evals/SERVICE_REPORT.md)和[早期评估](../tests/evals/REPORT.md)。

## 规格与验收记录

[船厂样例](../specs/004-shipyard-mcp/quickstart.md) · [执行模式](../specs/005-team-execution-modes/quickstart.md) · [专家交付](../specs/006-team-outcomes/quickstart.md) · [运行时分层](../specs/007-align-runtime-layers/quickstart.md) · [分工协调](../specs/008-coordinate-team-outcomes/quickstart.md) · [断点续接](../specs/009-resume-agent-interactions/acceptance.md) · [模块重构](../specs/010-organize-core-layers/acceptance.md)
