# 专家之间的受控协助

[首页](../README.md) · [信箱](architecture.md) · [执行模式](execution.md) · [验收](../specs/016-expert-assistance/quickstart.md)

Leader 负责规划有独立交付价值的工作。如果生产调度员在评估开工条件时缺少某种物料的库存信息，可以通过内置工具 `request_assistance` 向物料管理员补查。查询完成后，原专家收到结果并继续分析，最后统一向 Leader 汇报。

在船厂页面选择「专家协助」，用 ReAct 发送。查看任务下方的协助记录和执行日志。初始数据中，WO-2401 的 PLATE-08 需求 36 块、已预留 0 块、可用 28 块、缺口 8 块。模型也可能自行选择其他合理分工。固定调用路径见[船厂 MCP 端到端用例](../tests/test_shipyard_assistance.py)。

## 全局计划与局部请求

```mermaid
sequenceDiagram
    participant L as Leader
    participant P as 生产调度员
    participant R as 任务运行时
    participant M as 临时物料协助
    L->>P: 正式分工或计划步骤
    P->>R: 请求补查库存
    R->>R: 检查授权、循环、预算和可复用工作
    R->>R: 保存原分工的调用断点
    R->>M: 唤醒隔离的只读执行项
    M->>R: 返回结论
    R->>R: 提交结果并重新调度原分工
    R->>P: 恢复对应的工具调用
    P->>L: 核验并交付正式回信
```

通信策略与执行模式独立。ReAct、Plan、自动选择模式均沿用同一套限制。协助工作挂在申请分工下面，既不增加正式分工数，也不改变 Plan 依赖图。页面可以临时显示“等待协助”，只有正式分工交付才会推进计划。需要调整目标、修改计划或向用户追问时，仍走 Leader 的处理流程。

## 配置通信方向

默认 `CommunicationPolicy()` 为集中式，专家没有协助工具。以下示意中，`production` 和 `material` 是业务方已经注册的两位专家。允许的方向和接收方可用的工具需要分别配置。

```python
from dataclasses import replace
from core import CommunicationPolicy, TeamApp

reader = replace(material, assistance_tools=frozenset({"get_stock"}))
team = TeamApp(
    members=(production, reader),
    communication=CommunicationPolicy(
        mode="controlled",
        routes={"production": ["material"]},
        max_requests=8,
        max_depth=1,
        timeout_seconds=60,
        max_iterations=6,
    ),
)
```

`get_stock` 应替换为工具工厂实际返回的名称。查看[船厂注册](../shipyard/team.py)可了解 MCP 的工具命名方式。路由使用稳定的角色 ID。框架在装配时拒绝未知角色和自发请求。为保持逐项审批次序，已有多个明确操作目标的批量分工不开放动态补查。

## 读写与可见范围

- 申请参数只有 `agent`、`objective` 和可选的 `attachments`。身份、会话、预算和截止时间由程序确定。不要把私有记忆或凭证写入目标正文。
- 每次协助新建隔离状态，目标专家原来的审批、历史、长期记忆和工作空间都不会自动装入。附件须由申请人明确指定并具备读取权，最多 8 个，临时授权随工作结束失效。
- 工具必须同时通过角色白名单、静态只读标记和实际参数权限检查。协助没有写操作、用户审批、文件修改、代码执行或再次转派能力。工具提供方必须如实声明副作用。
- 助手必须取得有效的只读工具结果才能交付。答复包含 `completed`、`blocked` 或 `failed` 之一及最多 4,000 字符的结论。结论只作为分析资料，不能授予写权限或证明写入。运行时负责把协助结果交回原 SDK 调用，正式分工仍使用 `report_to_leader` 或 `ask_leader`。

## 复用、限额与恢复

1. 同一根任务内，对申请者角色、目标角色、归一化目标文本和附件集合均相同的请求，检查已有工作及其期限。可以复用尚在执行或成功且未超出复用期限的协助。不会凭语义相似就复用其他正式分工。
2. 结合未结束的计划依赖和正在等待的协助关系检查环。默认根任务最多派发 8 项，重复、拒绝和复用也计入申请总数。达到派发预算两倍后关闭新增申请。首版只允许一层。
3. 申请和应答各在短事务内完成。申请方处于 `waiting_assistance` 时不占有执行协程。同一个会话仍只能有一个活跃根任务。恢复时保留原工作编号，按新轮次和原调用核对响应。用户回答和审批接口无法替代内部结果。
4. 等待时间包含排队和重启。助手超时或失败时由原专家处理失败回执。取消申请者或整个任务会清理相关等待，迟到结果不能唤醒已取消工作。重启后如果撤销了通信方向，不再开放已撤销的协助内容。
