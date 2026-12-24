# 专家之间的受控协助

[首页](../README.md) · [信箱](architecture.md) · [执行模式](execution.md) · [船厂协助测试](../tests/host/test_shipyard.py)

Leader 负责规划有独立交付价值的工作。如果生产调度员在评估开工条件时缺少某种物料的库存信息，可以通过内置工具 `request_assistance` 向物料管理员补查。查询完成后，原专家收到结果并继续分析，最后统一向 Leader 汇报。

在船厂页面选择「专家协助」，用 ReAct 发送。查看任务下方的协助记录和执行日志。初始数据中，WO-2401 的 PLATE-08 需求 36 块、已预留 0 块、可用 28 块、缺口 8 块。模型也可能自行选择其他合理分工。固定调用路径见[船厂 MCP 端到端用例](../tests/host/test_shipyard.py)。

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
    R->>M: 调度隔离的只读执行项
    alt 缺少必要信息
        M->>R: ask_requester 只提交问题
    else 查询取得依据
        M->>R: 输出结论
    end
    R->>R: 提交结果并重新调度原分工
    R->>P: 恢复对应的工具调用
    P->>R: 补齐资料后完成原分工
    R->>L: 核验并自动交付正式回信
```

协助工作挂在原分工下面。它不增加正式分工数，也不改变计划依赖图。生产调度员仍需对开工条件的判断负责。Leader 只根据正式回信推进计划。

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

`get_stock` 应替换为工具工厂实际返回的名称。查看[船厂注册](../shipyard/team.py)可了解 MCP 的工具命名方式。路由使用稳定的角色 ID。框架拒绝未知角色和指向自己的请求。为保持逐项审批次序，已有多个明确操作目标的批量分工不开放动态补查。

## 计划步骤如何授权

**ReAct** 按上述团队方向决定哪些专家可以请求补查。**Plan** 在此基础上还需要 Leader 为当前步骤明确授权。自动模式沿用选定模式的规则。没有 `assistance` 字段的旧计划和省略该字段的新步骤均默认关闭。

例如，Leader 只把开工评估交给生产调度员，并允许其按需补查物料。下面是一个计划步骤，`agent` 使用名册中的专家全名，`allowed_agents` 使用目标角色 ID。

```json
{
  "id": "s1",
  "title": "核查开工条件",
  "agent": "生产调度员",
  "instruction": "核对 WO-2401 的工序与备料条件。已有资料不足时补查物料缺口。",
  "depends_on": [],
  "assistance": {
    "enabled": true,
    "allowed_agents": ["material"]
  }
}
```

若已有独立的物料查询步骤，优先通过 `depends_on` 传递结果，按需用 `attachment_steps` 转交快照。仅当仍可能缺少局部信息时，才授权补查。授权只表示允许，实际发生时才有协助记录。

- 开启协助必须给出非空且不重复的目标名单。关闭时省略整个字段，或使用 `{"enabled": false, "allowed_agents": []}`。
- 运行时核对原始投递、角色、步骤与轮次。步骤许可只能缩小团队范围，实际工具仍受目标专家的只读白名单和参数检查限制。
- 同一分工补充材料时沿用原授权。重排仅替换尚未派发的工作，新步骤重新验证。多目标批次不能开启协助，已授权的步骤不会被自动合并成批次。

## 缺少信息时问谁

统一使用 `ask_requester` 向**当前工作的请求方**提问，收件人由系统确定。

| 谁缺少信息 | 可用参数 | 谁收到问题 |
| --- | --- | --- |
| 临时协助专家 | 仅 `question` | 发起 `request_assistance` 的正式专家 |
| 正式专家 | `question`，可选 `progress`、`attachments` | 派发正式分工的 Leader |

例如物料管理员缺少工单号时，单独调用 `ask_requester(question="需要核对哪张工单？")`，结束本次协助。生产调度员通过原调用收到 `{"status":"need_information","content":"需要核对哪张工单？"}`。如果原信里已有 WO-2401，可补齐工单号重新发起协助。若原信也未说明工单号，生产调度员再向 Leader 提问。Leader 可直接补充、调整计划，只有需要用户确认时才调用 `ask_user`。

临时专家结束协助时，应用调用 [report_to_requester](../core/adapters/postgres/mailbox/assistance.py) 恢复申请它的原工作项。协助追问不会创建用户输入卡片。申请者直接收到问题，无需用户调用 `/answer`。新的补查仍占用协助预算。详见[逐级追问测试](../tests/features/test_plan_assistance.py)和[界面测试](../tests/session_switch.mjs)。

## 读写与可见范围

- 申请参数只有 `agent`、`objective` 和可选的 `attachments`。身份、会话、预算和截止时间由程序确定。不要把私有记忆或凭证写入目标正文。
- 每次协助新建隔离状态，目标专家原来的审批、历史、长期记忆和工作空间都不会自动装入。附件须由申请人明确指定并具备读取权，最多 8 个，临时授权随工作结束失效。
- 工具必须同时通过角色白名单、静态只读标记和实际参数权限检查。协助没有写操作、用户审批、文件修改、代码执行或再次转派能力。工具提供方必须如实声明副作用。
- 协助结果的状态为 `completed`、`need_information`、`blocked` 或 `failed`。只有取得有效只读依据，才能返回 `completed` 和最多 4,000 字符的结论。单独追问可在查询前返回，问题不能当作查询依据。协助结论也不能授予写权限或证明写入。

## 复用、限额与恢复

1. 同一根任务内，对申请者角色、目标角色、归一化目标文本和附件集合均相同的请求，检查当前授权、已有工作及其期限。可以复用尚在执行或成功且未过期的协助。追问、受阻与失败结果不会复用。系统不会凭语义相似就复用其他正式分工。
2. 结合未结束的计划依赖和正在等待的协助关系检查环。默认根任务最多派发 8 项，重复、拒绝和复用也计入申请总数。达到派发预算两倍后关闭新增申请。首版只允许一层。
3. 申请和应答各在短事务内完成。申请方处于 `waiting_assistance` 时不占有执行协程。同一个会话仍只能有一个活跃根任务。恢复时保留原工作编号，按新轮次和原调用核对响应。用户回答和审批接口无法替代内部结果。
4. 等待时间包含排队和重启。助手超时或失败时由原专家处理失败回执。取消申请者或整个任务会清理相关等待，迟到结果不能唤醒已取消工作。重启后如果撤销了通信方向，不再开放已撤销的协助内容。
