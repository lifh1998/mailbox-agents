# Mailbox Agents

基于 **AgentScope + FastAPI** 的多智能体协作框架。**Agent 之间通过信箱分工和回信，前端通过 SSE 订阅事件总线。**

[快速上手](docs/getting-started.md) · [架构与时序](docs/architecture.md) · [执行模式](docs/execution.md) · [审批与恢复](docs/interactions.md) · [HTTP 与 SSE](docs/api.md) · [扩展团队](docs/development.md) · [测试与评估](docs/testing.md)

| 核心机制 | 如何工作 |
| --- | --- |
| **持久化信箱** | Leader 投信后即可结束本轮。专家 Agent 各自维护上下文，并行调用工具，回信到达后再唤醒 Leader。 |
| **事件总线与 SSE 订阅** | 按会话推送分工、工具进度、审批卡和流式回答。前端断线后任务继续运行，重连时回放事件或恢复快照。 |
| **ReAct 与 Plan** | ReAct 根据回信逐步决策，Plan 按依赖关系派发步骤。每次提问都可手动切换或自动选择。 |
| **异步调度与断点恢复** | 任务入库后由调度器领取。澄清和审批期间保存断点，用户回应后由原 Agent 继续执行。外部写入结果不明时停止自动重试。 |

[![Mailbox Agents 架构。Leader 通过信箱与专家 Agent 双向通信，专家调用 MCP 工具。事件总线将执行进度通过 SSE 推送给订阅者。](docs/assets/mailbox-agents.png)](docs/architecture.md)

## 从一张工单开始

> WO-2401 现在能进入下一道工序吗？请分别核查生产进度和备料情况。

**生产调度员**和**物料管理员**分别通过 MCP 查询工序与库存，Leader 综合两封回信给出结论。继续要求预留钢板时，系统先预检，确实需要变更才申请审批。打开「执行日志」可以追溯每次投信、工具调用和审批结果。

## 本地运行

准备 Python 3.11+，设置百炼环境变量 `DASHSCOPE_API_KEY`，在虚拟环境中运行以下命令。

```bash
python -m pip install -r requirements.txt
python main.py
```

打开 [本地对话页](http://127.0.0.1:8000/)。模型调用会产生费用。船厂示例使用内存库存，重启 MCP 后重置。详见[环境配置与三轮示例](docs/getting-started.md)。

<p align="right"><sub>联系作者 · <a href="mailto:m17782246418@163.com">m17782246418@163.com</a></sub></p>
