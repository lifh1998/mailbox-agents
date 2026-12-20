# Mailbox Agents

基于 **AgentScope + FastAPI** 的多智能体协作框架。Leader 通过**持久化信箱**与专家 Agent 分工、追问和汇总，前端通过 **SSE 订阅事件总线**，实时查看进度、回信和审批请求。

[快速开始](#快速开始) · [使用指南](docs/getting-started.md) · [为什么使用信箱](docs/architecture.md) · [大工具结果处理](docs/artifacts.md) · [Python 沙箱](docs/sandbox.md)

[![Mailbox Agents 架构。Leader 通过信箱与专家 Agent 双向通信，专家调用 MCP 工具。事件总线将执行进度通过 SSE 推送给订阅者。](docs/assets/mailbox-agents.png)](docs/architecture.md)

## 核心功能

| 功能 | 支持的操作 |
| --- | --- |
| [信箱与异步调度](docs/architecture.md) | 并行委派给多位专家，接收结论、追问和附件，按回信唤醒 Leader。 |
| [ReAct 与 Plan](docs/execution.md) | 逐步决策或按计划依赖执行。每轮可手动选模式，也可交给模型选择。 |
| [角色与上下文](docs/execution.md#上下文与压缩) | 为每位专家配置独立提示词、工具和对话状态，按需压缩历史。 |
| [跨会话长期记忆](docs/memory.md) | 按用户和角色保存偏好与历史事件，支持自动提取、按需召回和经确认的修改与遗忘。默认关闭。 |
| [人工协作与恢复](docs/interactions.md) | 向用户澄清问题，逐项审批工具调用，从原角色的断点继续执行。 |
| [实时订阅与历史日志](docs/api.md) | 查看流式回答和任务进度，断线后重新订阅，按任务回看执行记录。 |
| [大工具结果处理](docs/artifacts.md) | 将大结果保存为快照，按需分页、筛选、排序、聚合，通过信箱分享附件。 |
| [文件工作空间](docs/workspaces.md) | 按用户、会话、角色和任务控制文件可见范围，支持下载、收藏、共享和配额回收。 |
| [Python 沙箱](docs/sandbox.md) | 在独立的 WASI 实例中分析已授权数据，关联多份文件并生成报告。 |

## 快速开始

准备 Python 3.11+，将百炼 API Key 设置为环境变量 `DASHSCOPE_API_KEY`。在项目根目录激活虚拟环境后运行以下命令。

```bash
python -m pip install -r requirements.txt
python main.py
```

打开[本地对话页](http://127.0.0.1:8000/)，新建或打开会话，选择「自动」、ReAct 或 Plan，输入问题并发送。点击「执行日志」可查看分工、工具调用和专家回信。

各系统的安装命令、模型配置和多轮操作见[使用指南](docs/getting-started.md)。模型调用会产生费用。默认应用仅供本地演示，用户 ID 没有登录验证。

[接入自己的专家与工具](docs/development.md) · [HTTP 与 SSE 接口](docs/api.md) · [测试与评估](docs/testing.md)

<p align="right"><sub>联系作者 · <a href="mailto:m17782246418@163.com">m17782246418@163.com</a></sub></p>
