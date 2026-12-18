# 设计依据

## 跨进程认领与 SSE

借鉴 AgentScope 的共享唤醒、会话执行权和事件回放。SQLite 继续拥有待办、信箱及快照，租约和任务认领一起提交，以免在两个后端登记同一待办。Redis Stream 作为有界事件回放，Pub/Sub 只缩短唤醒和取消延迟。选择同机数据库短事务，进程间可复用现有审批凭据与信件原子确认。 [AgentScope 调度器](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/app/_manager/_wakeup_dispatcher.py)

## 角色与提示词的归属

采用 `AgentRole`、`AgentTeam` 和按角色独立的 Markdown 提示词。学习助手团队保留现有持久执行键，配置声明角色名称、入口与分派名单。Runner 使用有限的声明式字段来控制输出、审批工具和交付凭据。会话视图是只读的数据投影接口。审批的提交顺序和取消状态由 Runner 保持一致。

## 请求持久化与唤醒

决策是由 SQLite 任务记录持有用户输入、审批决定和待处理的信件引用。事务提交后再发进程内唤醒信号，启动和周期扫描补齐丢失的信号。官方 AgentScope 采用持久输入队列、在途记录与恢复扫描。演示的单进程部署可以复用现有事件循环和调度器，用数据库行承载对应状态。 [官方 ChatInputQueue](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/app/_manager/_chat_input_queue.py) · [官方 WakeupDispatcher](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/app/_manager/_wakeup_dispatcher.py)

## 信件确认与任务完成

让收信确认与包含该信件的会话快照在同一短事务提交，保留任务记录以继续跟踪执行。再用另一条明确的事务边界处理执行项结束与后续工作登记。已经通过工具提前寄出的信件应在工具事务内产生后续待执行项，直到本轮关闭时仍可见。两条边界都使用同一个 SQLite 连接上的明确事务。网络调用、模型推理和 SSE 发布在事务之外。本期的中断模型是服务进程退出，现有 WAL 与 `synchronous=NORMAL` 可用于该范围。整机断电的耐久性需另选同步设置。 [SQLite 事务](https://www.sqlite.org/lang_transaction.html) · [SQLite 同步选项](https://www.sqlite.org/pragma.html#pragma_synchronous)

## AgentScope 的续跑边界

挂起审批时保留原 `reply_id` 及其调用，仍在等待的匹配调用使用 `UserConfirmResultEvent` 恢复。普通的 `reply_stream(None)` 可以用保存的上下文开始一轮，框架会为普通路径建立新的回复上下文。框架接收 `Msg` 时会追加输入，因此任务需要记录输入是否已纳入持久快照，恢复时据此决定是否传入原消息。恢复策略以任务输入、最后一次已提交的接收情况、结果存根和已验证的业务操作为依据。信箱工具会写库，通过稳定投递键实现重试去重。未知的外部效果显示中断并留待核实。调度器使用任务种类和恢复策略，学习计划成员的分工和汇总留在 Agent 适配层。 [官方 ChatService](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/app/_service/_chat.py) · [官方 Agent 实现](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/agent/_agent.py) · [信箱工具](../../core/agents/mailbox/tools.py)

## 根任务与会话归属

根任务和执行项使用同一张任务表，以根任务 ID 关联。根任务状态取决于仍待处理的执行项、交接与外部输入。每个 Agent 会话仍按角色串行，与前端会话归属和整组取消范围独立。信箱中间件按根任务筛选模型输入中的回信和工具结果。角色可用持久化交付键声明额外的完成条件。 [信箱中间件](../../core/agents/mailbox/middleware.py)

## 断线与页面重建

内存总线用实例标识与会话内序号生成游标。Redis 总线用 Stream 条目 ID 生成共享游标。新连接或游标失效时，先取得总线的当前位置，再用 SQLite 会话视图建立基线，从该位置继续接收增量。页面用会话快照恢复聊天、审批和任务列表，左栏从新基线开始累积实时进度。官方也把回复和会话状态保存与回放游标推进关联，且会裁剪回放日志。 [官方 ChatService 检查点](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/app/_service/_chat.py) · [现有 SSE 路由](../../api/routes.py)
