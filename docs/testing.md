# 关键回归测试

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

## 按模块验证

- [features](../tests/features/) 覆盖协作、执行、记忆、交互与工作空间。
- [host](../tests/host/) 覆盖 HTTP、事件流、认证和船厂团队。
- [storage](../tests/storage/) 覆盖并发、数据库迁移和自定义检查点。共用的脚本模型与临时库夹具放在 [support](../tests/support/)。
- [test_architecture.py](../tests/test_architecture.py) 检查依赖方向和功能之间的循环引用。`node tests/session_switch.mjs` 从网页入口解析模块并验证交互和路径。

从仓库根目录运行 `python -m unittest tests.features.test_memory tests.features.test_memory_index tests.features.test_memory_history tests.features.test_memory_conflicts` 可单独检查记忆。安装 [requirements-milvus.txt](../requirements-milvus.txt) 后会额外启动临时 Milvus Lite，使用模拟的百炼 HTTP 响应和真实索引检查读写、重开、隔离和删除。未安装时仅跳过这项集成用例。其他模块使用相同命令，替换模块名即可。

| 模块 | 重点检查 |
|---|---|
| [test_mailbox](../tests/features/test_mailbox.py) | 并发提交、投递及确认原子性、租约接管、合并收信、自动交付恢复 |
| [test_plan_assistance](../tests/features/test_plan_assistance.py) | 依赖解锁、循环依赖、重排、步骤级只读权限和逐级追问 |
| [test_interactions](../tests/features/test_interactions.py) | 审批事务回滚、连续审批、重启、冲突决定和未知外部写入 |
| [test_shipyard](../tests/host/test_shipyard.py) | 真实船厂 MCP 查询、协助越权拦截、库存变化和预留审批 |
| [test_sessions](../tests/host/test_sessions.py) | HTTP 用户隔离、SSE 断线补读、慢订阅者、Redis 双客户端通知 |
| [test_context](../tests/features/test_context.py) | 自动与主动压缩、摘要失败降级、结构化首步决策重试 |
| [test_memory](../tests/features/test_memory.py) | 手动写入、后台摘录、跨会话注入、隔离、去重、过期和遗忘 |
| [test_memory_index](../tests/features/test_memory_index.py) | 索引回填、迟到写入、重试、过期清理、故障降级与真实 Milvus Lite |
| [test_memory_history](../tests/features/test_memory_history.py) | 成功问答来源、关键词降级、角色限制、回填与遗忘 |
| [test_memory_conflicts](../tests/features/test_memory_conflicts.py) | 跨主题候选、审批拒绝、并发失效、自动写入保护 |
| [test_workspace](../tests/features/test_workspace.py) | 大结果分页与统计、原始证据、附件授权、WASI 运行边界 |
| [test_postgres_concurrency](../tests/storage/test_postgres_concurrency.py) | 独立会话不相互阻塞、并发领取、断线、保存点和调度公平性 |
| [test_migrations](../tests/storage/test_migrations.py) | 旧表升级、重复启动、历史脚本变更拒绝 |
| [test_session_pages](../tests/host/test_session_pages.py) | 百轮首屏、前翻、增量事件、跨工具重放与旧会话投影 |
| [test_identity](../tests/host/test_identity.py) | 身份校验、请求归属、同源校验、就绪和存活探针 |
| [test_checkpoints](../tests/storage/test_checkpoints.py) | 无 SDK 冷导入、自定义状态格式、检查点回滚与增量投影 |
| [test_architecture](../tests/test_architecture.py) | 内核分层与外部依赖方向 |

浏览器交互用例见 [session_switch.mjs](../tests/session_switch.mjs)，执行 `node tests/session_switch.mjs` 需要 Node.js 22.7 或更高版本。用例在模拟 DOM 和网络中加载实际页面模块，覆盖身份切换、审批与追问、流式回复、重连去重和执行层级。

没有本地沙箱依赖时会跳过真实 WASI 执行测试。可安装 [requirements-sandbox.txt](../requirements-sandbox.txt) 后复验。首次编译可能需要约一分钟。

## 检索质量对照

在仓库根目录执行 `python -m tests.memory_quality`。使用 7 条合成资料、12 个正例和 4 个负例。固定概念向量用于回归排序规则，程序用精确余弦计算相似度，无需数据库。真正的 Milvus 过滤和持久化由上面的集成测试验证。

- Hit@3 为正例中正确答案进入前三的比例。MRR@3 使用正确答案名次的倒数求平均，未进入前三记 0。
- false_positive_rate 为无关问题返回任何结果的比例。misses_or_not_first 列出漏召、错排和误召。
- 可传 `--k 5 --min-score 0.5` 改变比较参数。建议分开调参和验收样本，避免在少量问题上过拟合。
- 显式传入 `--live` 才使用百炼编码器，发送合成文本并产生费用。默认 Flash 512 维。启用 `TEAM_MEMORY_MILVUS=on` 时读取配置中的模型、维度及阈值，不读会话或写入索引。

## 手工复现

1. 按[上手示例](getting-started.md)先用 Plan 查询，再切换到 ReAct，核对当前会话保留的历史。
2. 发起两项独立预留，在第一张审批卡上选择拒绝。第二张出现后刷新页面，核对工单和数量再选择同意。预期一份分工、两项独立结果和一封专家回信。详见[连续审批](interactions.md#同一分工如何连续审批)。
3. 在一次长任务中关闭页面，用同一会话 ID 重开。核对任务状态、专家回信及历史日志。重启 MCP 会恢复初始库存，测试页面重连时保持服务进程运行。
4. 打开[执行日志](getting-started.md#查看执行日志)，对同一任务切换「普通」与「调试」。在「调用层级」下核对同名工具调用与返回的配对。在「时间顺序」下核对重连前后的记录序号不重复。数据库中的快照和工具数据仍可能包含敏感内容，导出时请按权限处理。
