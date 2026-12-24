# Mailbox Agents

基于 **AgentScope + FastAPI** 的多智能体协作框架。Leader 通过**持久化信箱**与专家 Agent 分工、追问和汇总，前端通过 **SSE 订阅事件总线**，实时查看进度、回信和审批请求。

[快速开始](#快速开始) · [一键部署](docs/deployment.md) · [专家协助](docs/assistance.md) · [使用指南](docs/getting-started.md) · [为什么使用信箱](docs/architecture.md) · [大工具结果处理](docs/artifacts.md) · [Python 沙箱](docs/sandbox.md)

[![Mailbox Agents 架构。Leader 通过信箱与专家 Agent 双向通信，专家调用 MCP 工具。事件总线将执行进度通过 SSE 推送给订阅者。](docs/assets/mailbox-agents.png)](docs/architecture.md)

## 核心功能

| 功能 | 支持的操作 |
| --- | --- |
| [信箱与异步调度](docs/architecture.md) | 并行委派给多位专家。ReAct 可合并普通查询回信，追问和异常及时处理，Plan 按依赖逐步推进。 |
| [受控专家协助](docs/assistance.md) | ReAct 按团队策略补查，Plan 按步骤授权只读协助。专家向各自的请求方追问，运行时自动交付最终答复。 |
| [存储与部署](docs/deployment.md) | 内置 PostgreSQL 驱动，可注入其他存储实现。支持 PostgreSQL 连接池与版本迁移、Redis 订阅、独立验收和可选身份验证。 |
| [ReAct 与 Plan](docs/execution.md) | 逐步决策或按计划依赖执行。每轮可手动选模式，也可交给模型选择。 |
| [角色与上下文](docs/execution.md#上下文与压缩) | 为每位专家配置独立提示词、工具和对话状态，按需压缩历史。 |
| [跨会话长期记忆](docs/memory.md) | 按用户和角色保存偏好与事实，支持冲突确认、访问衰减与 Milvus 混合检索。可单独开启历史问答检索并追溯原会话。默认关闭。 |
| [人工协作与恢复](docs/interactions.md) | 向用户澄清问题，逐项审批工具调用，从原角色的断点继续执行。 |
| [实时订阅与执行日志](docs/getting-started.md#查看执行日志) | 实时查看进展，按时间或调用层级回看分工、协助和审批。调试视图可核对工具结果、模型用量与耗时。 |
| [大工具结果处理](docs/artifacts.md) | 将大结果保存为快照，按需分页、筛选、排序、聚合，通过信箱分享附件。 |
| [文件工作空间](docs/workspaces.md) | 按用户、会话、角色和任务控制文件可见范围，支持下载、收藏、共享和配额回收。 |
| [Python 沙箱](docs/sandbox.md) | 在独立的 WASI 实例中分析已授权数据，关联多份文件并生成报告。 |

## 代码导航

| [应用宿主](app/) | [框架内核](core/) | [船厂示例](shipyard/) | [网页](web/) |
|---|---|---|---|
| HTTP、认证、应用服务、资源装配 | [团队](core/team/) · [运行时](core/runtime/) · [按功能查代码](core/features/) | 专家说明、MCP 工具与操作核验 | 对话、工作空间和执行日志 |

[目录职责、依赖图与旧版导入迁移](docs/development.md#目录与分层)

## 快速开始

在已安装 Docker 和 Compose 的 Linux 主机上，按[部署指南](docs/deployment.md)配置百炼按量密钥后执行以下命令。仅运行离线验收可用 `bash deploy.sh verify`，无需密钥。

```bash
git clone https://github.com/lifh1998/mailbox-agents.git
cd mailbox-agents
bash deploy.sh release
```

打开[对话页](http://127.0.0.1:8010/)，选择「自动」、ReAct 或 Plan，发送问题后可查看分工、协助和执行日志。远程服务器请通过 SSH 隧道访问。网页默认使用演示身份并仅绑定本机。多人使用时请启用[身份验证](docs/deployment.md#身份验证)，配置安全访问通道。长会话默认显示最近 40 条消息，可向前翻页。

[本地 Python 启动与多轮使用](docs/getting-started.md)需要 PostgreSQL。旧 SQLite 文件保留在原处，不会自动迁移。真实模型调用会产生费用。

[接入自己的专家与工具](docs/development.md) · [HTTP 与 SSE 接口](docs/api.md) · [关键回归测试](docs/testing.md)

<p align="right"><sub>联系作者 · <a href="mailto:m17782246418@163.com">m17782246418@163.com</a></sub></p>
