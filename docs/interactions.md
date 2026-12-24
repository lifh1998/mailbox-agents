# 澄清、审批与故障恢复

[返回首页](../README.md) · [信箱与调度](architecture.md) · [执行模式](execution.md) · [HTTP 调用示例](api.md)

## 谁发起，谁恢复

| 场景 | 发起方 | 用户看到的内容 | 下一步 |
|---|---|---|---|
| 用户没有说清工单 | Leader 的 `ask_user` | 问题、可选的候选项和自由输入框 | 提交 `/answer`，由原 Leader 继续处理 |
| 正式专家缺少必要条件 | `ask_requester(question, progress, attachments)` | 一封向 Leader 请求补充的回信，进展和附件可选 | Leader 可直接补充、发起用户澄清或调整分工 |
| 临时协助专家缺少查询条件 | `ask_requester(question)` | 协助方向发起补查的专家追问，无用户输入卡片 | 原专家收到 `need_information`，自行补齐条件或继续向 Leader 提问 |
| 专家准备执行需审批的工具 | 发起调用的角色和 AgentScope 权限检查 | 标题、说明、操作预览和批准或拒绝按钮 | 提交 `/decision`，决定交回原调用方 |

只有 Leader 可以通过 `ask_user` 向用户澄清。专家追问的收件人由[分工与协助关系](assistance.md#缺少信息时问谁)决定。工具审批由权限和已登记的调用确定，审批摘要 Agent 只生成文案。用户拒绝时对应调用会被拒绝，同一批次的其他独立目标仍可继续。

## 同一分工如何连续审批

一份分工对应一个专家 Agent 的收件 Job。例子是让物料管理员为 WO-2401、WO-2402 分别预留 10、12 块 PLATE-08 钢板。该专家按顺序核验两个目标，每次只展示一个调用。第一项被拒绝或预检未通过时仍继续另一独立目标，最后只发一封回信。

| 标识 | 生命周期 |
|---|---|
| `root_job_id` | 从本次用户请求到最终汇总，包含所有分工 |
| `job_id` | 一份具体工作，从收件到交付不变。原信和计划步骤始终绑定到它 |
| `actor_session_key` | 获取发起交互的角色快照，同一角色的其他工作继续排队 |
| `reply_id` | 一条 AgentScope 回复，可以包含多个待确认调用 |
| `tool_call_id` | 一次工具调用，和会话、回复共同定位一张卡片 |
| `turn_id` | 接受一次新的用户输入就生成一轮执行。故障重试沿用该轮次 |

1. [单轮执行器](../core/runtime/turn.py) 在 SDK 请求确认或澄清时保存快照。[任务存储](../core/adapters/postgres/storage.py) 在同一事务中登记待处理的 [交互](../core/contracts/interactions.py)。每个 Job 同时至多一项待处理交互。
2. [页面](../web/app/main.js) 调用 `POST /api/sessions/{session_id}/decision`，传入 `reply_id`、`tool_call_id`、`approved` 和可选的 `request_id`。[会话层](../core/features/session/interaction.py) 核对原始请求。[交互仓库](../core/adapters/postgres/execution/interactions.py) 原子地保存决定、生成新轮次、重置本轮故障计数，并将原 Job 重新排队。相同提交返回原回执。冲突、错误调用和第二次审批省略调用 ID 返回 409。
3. 事务提交后通知调度器和订阅者。[续接器](../core/features/interaction/continuation.py) 检查原回复、调用编号、工具名和参数，把一个决定交回原 Agent。下一次暂停重复上述流程。[会话事件](../core/features/session/subscriptions.py) 会过滤过期的卡片。
4. 本地写入可用 `commit_effect` 让业务提交与该调用的凭据共享事务。外部写入开始前登记一次执行。已开始且无法核实结果时停止，需核对实际业务状态。取消后已完成的操作仍生效。船厂 MCP 重启后会重置演示库存。

PostgreSQL 驱动在指定 schema 中初始化表结构。同一 schema 中仅剩快照的旧审批会在第一次提交时补登记。旧版 SQLite 文件不会自动导入。切换数据库前请先结束运行中的工作，核对待审批和外部写入，并同时更新前后端。旧客户端仅在第一张无歧义的审批卡上允许省略调用 ID。

```mermaid
sequenceDiagram
    participant U as 用户
    participant M as 物料管理员
    participant D as 任务与交互存储
    participant T as MCP
    M->>T: 预检 WO-2401 目标总量 10
    M->>D: 保存 J3 的第一个调用和状态
    D-->>U: 展示第一张审批卡
    U->>D: 拒绝第一项
    D->>M: 原 J3 换轮恢复
    M->>T: 预检 WO-2402 目标总量 12
    M->>D: 保存 J3 的第二个调用和状态
    D-->>U: 展示第二张审批卡
    U->>D: 批准第二项
    D->>M: 原 J3 再次换轮恢复
    M->>T: 提交 WO-2402 并复核库存
    T-->>M: 返回写入结果
    M->>D: 运行时向 Leader 投递一封含两项结果的回信
```

图中省略了服务层、SSE 和调度器。使用初始样例库存时，第一单仍预留 0 块，第二单从 4 块改为 12 块，剩余可用 20 块。业务结果由工具回执确定。任务执行成功也可能包含一项用户拒绝的操作。

## 本地文件审批如何恢复

`share_file` 和 `pin_file` 的变更只涉及当前数据库。用户批准后，[存储层](../core/adapters/postgres/storage.py)校验执行租约、交互轮次、调用 ID、工具和参数。文件变更、提交标记和简短的结果描述在同一事务保存。失败时一起回滚，重复提交会被拒绝。

如果事务已经提交，而进程在保存 AgentScope 状态前退出，[续接器](../core/features/interaction/continuation.py)会补回原调用的结果，让 Agent 继续本轮工作。旧版已经标记为开始执行、却没有完成凭据的操作仍需人工核实。外部 MCP 写入也沿用结果未知时停止自动重放的规则。详见[本地操作提交逻辑](../core/adapters/postgres/storage.py)。

## 单目标与多目标

ReAct 分工和 Plan 步骤共用 [OperationScope](../core/features/mailbox/operations.py)。单目标传 `target`。同一专家的多项独立操作传 `targets`，最多 12 项。只有注册了 `MemberRegistration.batch_operation` 的角色支持多目标。业务函数将一项完整目标转换成 `Operation(工具名, 参数, 资源标识)`，参见 [reservation_operation](../shipyard/team.py)。同批重复资源和未授权工具会在执行前被拦截。

初始草案全部为同一受支持专家的同类单目标时，框架会尝试合并。存在依赖、步骤已授权协助、需要复核、要求独立交付（`separate_delivery=true`）或合并后指令过长时保留原分工。用户要求分别审批仍可合并。显式多目标批次由 [BatchRouting](../core/features/orchestration/batch.py) 按已有工具结果选择下一项，通过 AgentScope 正常执行权限检查与调用。专家回信逐项记录结果，混合结果不会解锁依赖全部成功的后续步骤。

## 回信和核验

同一专家可以连续接收多项分工。Leader 在根任务内汇总已收回信。专家可参考自己和 Leader 的历史对话，执行记录只取当前分工。审批恢复时沿用原分工，排队中的后续分工不参与当前审批。续件需要带上必要上下文，计划依赖结果随新分工提供。

正式专家同一轮可以直接输出结论，或者在缺少必要条件时单独调用 `ask_requester` 追问。两条路径都交给原请求方。追问已经投递时，本轮不再自动发送第二封回信。

普通文本按 `completed` 处理。需要附带文件或指定状态时，最终答复可以采用单个 JSON 对象。

```json
{
  "content": "已核查 WO-2401。PLATE-08 需求 36 块，可用 28 块，缺口 8 块。",
  "status": "completed",
  "attachments": ["res_0123456789abcdef0123456789abcdef"]
}
```

示例中的文件 ID 需要替换为当前专家有权分享的真实结果 ID。没有附件时可省略 `attachments`。状态可取 `completed`、`no_change`、`blocked`、`failed`，省略时默认完成。正文不能指定收件人、伪造用户拒绝或提供审批凭据。

[执行器](../core/runtime/turn.py)先核对交互恢复和工具结果，再从本次回复中提取最后一次工具调用、结果或来信后的[最终正文](../core/features/mailbox/turn.py)。它保存本轮交付检查点，通过 [MemberMailbox.report_to_requester](../core/features/mailbox/tools.py) 自动核验并投信。该方法只供应用调用。可恢复的执行项重试时会检查投递键和检查点，已有回信就结束本轮，已保存正文但未投递时只续接交付。没有可核验操作回执时，空答复、无效交付字段或越权附件会导致交付失败。若审批已产生可核验的操作回执，即使模型的结论格式异常，应用仍可丢弃无效正文和附件，仅交付真实操作结果。相关回归见[专家交付测试](../tests/features/test_mailbox.py)和[附件测试](../tests/features/test_workspace.py)。

[操作回执](../core/features/mailbox/evidence.py) 区分预检拦截、用户拒绝、批准后成功、批准后失败和缺少执行凭据。正式回信、后续记忆和操作汇总使用核实后的状态。执行日志中的阶段输出、工具结果和正式回信可分别查看。专家可注册 `describe_outcome(target, state, output)` 生成面向用户的补充说明。只选择该角色允许公开的字段。示例见[物料预留](../shipyard/reservation.py)。拒绝时没有执行结果，展示的目标数量仅代表申请值。

**声明了操作目标的分工，需要由程序确认操作结果。** 专家只用文字声称已完成或无需变更时，缺少依据会得到 `missing_evidence`，步骤受阻且不会解锁依赖。正式专家在同批调用中同时提问和操作时，运行时会拦截混发的追问，业务调用仍按权限检查。

提供 `verify` 时，两种模式都只核对本次分工的显式目标和最后一条成功只读回执。业务核验函数只读取传入数据，返回 `Finding` 或 `None`。核验命中时，运行时记录 `resolve` 并将结论交给 Leader。核验只说明该次读取时的状态。

| 工具结果 | 后续行为 |
|---|---|
| 预检已核实达到目标 | 业务工具通过权限检查返回结构化的 `Finding(status="no_change", ...)` 并阻止实际写入。步骤可继续，普通拒绝文案不能代替核验 |
| 用户明确拒绝 | 保留拒绝，不写入，依赖成功的后续步骤跳过 |
| 审批后业务系统明确拒绝 | 受信适配器校验返回值，在错误回执的 metadata 中设置 `core.contracts.outcomes.CONFIRMED_FAILURE` 为 `True`。该步骤失败，独立步骤仍可继续 |
| 外部写入超时、回执不完整或身份不匹配 | 停止自动执行，先核实业务状态。不要给这种错误设置明确失败标识 |

船厂只给具有完整预留目标的分工装配写工具。工单和物料编码去除首尾空白并统一为大写，同批中同一资源出现两次会在写入前被拒绝。工具检查工单、物料、总量和单位，之后仍需用户批准。续件需要显式提供完整目标。审批恢复使用原始调用和目标。目标由 Leader 从请求中提取，业务接入方仍应核查参数与访问权限。

## 故障恢复

[调度器](../core/runtime/dispatch.py)定期扫描任务并维护执行租约。[领取逻辑](../core/adapters/postgres/execution/jobs.py)默认给出 15 秒租约，正常情况下每 2 秒续租。[写入保护](../core/adapters/base.py)会核对所有者、执行轮次、尝试次数、租约和取消状态。

| 中断点 | 恢复行为 |
|---|---|
| 消息已入库，HTTP 响应丢失 | 用原 `request_id`、相同内容和模式重试，返回首次受理凭据 |
| 信件已提交，调度通知丢失 | 通过启动扫描或周期扫描领取待执行工作 |
| 用户关掉了浏览器 | 执行继续。重连时尝试回放，游标失效时以最新会话快照恢复 |
| 已保存审批卡，用户尚未决定 | 保留待审批状态，重开会话可继续。系统不会代替用户同意 |
| 执行器异常退出 | 租约到期后检查可重试性和已提交的凭据。普通可重试工作每轮最多尝试 3 次，已提交的效果单独核验 |
| 外部写入已经开始，结果无法确认 | 停止自动重放并报告中断。先到业务系统核实实际结果，再决定下一步 |
| 船厂 MCP 重启 | 内存库存回到示例初值。会话和工具历史可保留，当前库存需重新查询 |

外部系统与框架数据库之间没有分布式事务。生产接入时，推荐业务方提供写入幂等键和按操作编号查询结果的接口。

可复现的边界场景见[连续审批测试](../tests/features/test_interactions.py)、[船厂预留验收](../tests/host/test_shipyard.py)和[记忆审批恢复](../tests/features/test_memory.py)。
