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
| [回信聚合](../tests/test_mail_readiness.py)与[模型追踪](../tests/test_model_trace.py) | `python -m unittest tests.test_mail_readiness tests.test_model_trace` |
| [受控专家协作](assistance.md)与 PostgreSQL | `python -m unittest discover -s tests -p "test_assistance*.py"` |
| [内部追问](assistance.md#缺少信息时问谁)与[自动回信](interactions.md#回信和核验) | `python -m unittest tests.test_ask_requester tests.test_member_delivery tests.test_artifact_mail` |
| 专家 Agent 的分工、回信和上下文隔离 | `python -m unittest tests.test_coordination tests.test_member_delivery tests.test_context` |
| 模式选择和计划步骤 | `python -m unittest tests.test_modes` |
| 重复审批、重启和批次写入 | `python -m unittest tests.test_interactions tests.test_operation_batch` |
| 船厂 MCP 工具和预留规则 | `python -m unittest tests.test_shipyard` |
| [大结果与附件](artifacts.md) | `python -m unittest tests.test_artifact_runtime tests.test_result_query tests.test_artifact_mail tests.test_artifact_store` |
| [文件工作空间](workspaces.md) | `python -m unittest tests.test_user_scope tests.test_workspace_api tests.test_workspace_storage tests.test_workspace_tools` |
| [Python 沙箱与 Plan 分析](sandbox.md) | `python -m unittest tests.test_sandbox tests.test_plan_workspace` |
| [跨会话长期记忆](memory.md) | `python -m unittest discover -s tests -p "test_memory*.py"` |
| [协作可靠性](architecture.md)与资源治理 | `python -m unittest tests.test_mail_readiness tests.test_file_approval_recovery tests.test_role_identity tests.test_sandbox_queue tests.test_session_window tests.test_workspace_storage tests.test_artifact_runtime` |

## 手工复现

[用户工作空间](workspaces.md)和[沙箱](sandbox.md)相关测试覆盖同名会话隔离、文件管理审批、配额回收、Plan 三阶段与真实 WASI 计算。运行真实计算测试需要另装 `requirements-sandbox.txt`，未安装时相关测试跳过。首次编译可能需要约一分钟。

前端会话切换可单独运行 `node tests/session_switch.mjs`（Node.js 22.7+）。该用例在模拟 DOM 和网络中加载实际界面代码。

1. 按[上手示例](getting-started.md)先用 Plan 查询，再切换到 ReAct，核对当前会话保留的历史。
2. 发起两项独立预留，在第一张审批卡上选择拒绝。第二张出现后刷新页面，核对工单和数量再选择同意。预期一份分工、两项独立结果和一封专家回信。详见[连续审批](interactions.md#同一分工如何连续审批)。
3. 在一次长任务中关闭页面，用同一会话 ID 重开。核对任务状态、专家回信及历史日志。重启 MCP 会恢复初始库存，测试页面重连时保持服务进程运行。
4. 打开[执行日志](getting-started.md#查看执行日志)，对同一任务切换「普通」与「调试」。在「调用层级」下核对同名工具调用与返回的配对。在「时间顺序」下核对重连前后的记录序号不重复。数据库中的快照和工具数据仍可能包含敏感内容，导出时请按权限处理。

## 在线评估

[DeepEval 评测说明](../tests/evals/README.md)提供隔离环境与复跑命令。该套件使用真实通义模型和独立 MCP 库存，会产生模型调用费用。评估数据集包含 22 组固定脚本，支持按故障类型选择子集。历史结论见[两轮回归](../tests/evals/SERVICE_REPORT.md)和[早期评估](../tests/evals/REPORT.md)。

## 关键回归用例

[船厂样例](../tests/test_shipyard.py) · [执行模式](../tests/test_modes.py) · [专家交付](../tests/test_outcomes.py) · [分工协调](../tests/test_coordination.py) · [断点续接](../tests/test_interactions.py) · [模块分层](../tests/test_architecture.py)
