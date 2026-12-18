# 009 连续交互验收记录

2026-12-16 在 Windows 和 Python 3.11 环境使用仓库虚拟环境执行。临时 SQLite 测试库、脚本模型、真实 AgentScope 和本地船厂 MCP 子进程。未使用线上模型、线上账户、EDD 评分或运行中实例的数据。

## 结果

| 验收项 | 验证结果 | 主要测试 |
|---|---|---|
| SC-001 | 同一 Job、同一回复、两个独立调用。四种决定组合均只执行获批项。单次推理同时给出 A、B 也按顺序审批。 | [交互测试](../../tests/test_interactions.py) |
| SC-002 | 连续澄清、审批后澄清、旧卡重放、参数变更、并发相反决定、换轮租约、连续四次暂停和真正重试耗尽均通过。 | [交互测试](../../tests/test_interactions.py)、[任务测试](../../tests/test_jobs.py) |
| SC-002 | 重开数据库时能够恢复第二张卡，取消保留第一项结果。模拟 A 的结果已保存但 B 还未检查权限时退出，只继续 B。缺少外部执行结果时中断并要求核对。 | [恢复测试](../../tests/test_interactions.py)、[执行器](../../tests/test_runner.py) |
| SC-003 | ReAct 和 Plan 各覆盖直接传入目标列表及先生成两份同类初稿。均为一份分工、两次决定、一封回信。拒绝 WO-2401、同意 WO-2402，PLATE-08 最终预留分别为 0、12，可用 20。第一项超限时只有第二项进入审批。 | [本地 MCP 批次](../../tests/test_operation_batch.py) |
| SC-004 | 旧版暂停快照和历史保留。依赖、独立交付和需要复核的工作不自动合并。混合结果不能释放要求全部成功的后续步骤。 | [协调测试](../../tests/test_coordination.py)、[模式测试](../../tests/test_modes.py)、[分层测试](../../tests/test_architecture.py) |

- 执行 `.venv/Scripts/python.exe -B -X utf8 -m unittest discover -s tests`，耗时 73.007 秒，共 158 项，157 项通过，0 失败，Redis 集成测试因未配置 `TEST_REDIS_URL` 跳过 1 项。
- `node --check web/app.js` 通过。另在 Node 中模拟页面控件，验证 A 拒绝、B 卡先到但快照未更新时阻止点击、快照更新后批准 B。未在真实浏览器中执行。
- 自动验证覆盖执行协议、工具和库存。真实模型能否从任意表述中正确提取目标仍取决于模型。MCP 的演示库存随子进程重置，重开数据库的测试不代表跨进程保存库存。
