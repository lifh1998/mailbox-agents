# 会话边界

- ConversationUseCases 封装应用对请求的处理。默认 ConversationService 继承这些用例并接入 AgentRuntime。TeamApp 组合成员资源与会话服务，提供给 HTTP 和脚本。
- Job 保存执行身份、会话归属、状态、提交标记、原始输入和租约。根状态按原优先级聚合子项，计划未汇总时不可标记成功。
- ConversationReader 提供只读任务、计划和历史查询，ConversationStore 增加事务与受理能力。Storage 补充智能体检查点和执行能力。
- SessionSnapshot 提供 reply_id、等待状态、已展示消息、澄清、审批预览和调用映射。视图只使用当前根任务的活动断点，并兼容旧入口断点。
- JobRuntime 暴露启动、关闭、停止检查与唤醒。变更通知先读取已提交的快照，随后唤醒执行。
- 会话事件保持原游标格式。过期问题、审批事件不再下发。
- ConversationBus 负责带任务标识的统一事件封装，listen 管理订阅生命周期。驱动决定游标有效性与消息顺序。
- DispatchStore 和 MailboxStore 分别限定调度及回信操作。BaseJobStorage 统一租约检查、检查点和任务结算，驱动提供事务及原子写入。
- ExecutionHistory 统一脱敏、事件归属和幂等键，SQLiteHistory 按根任务与事件键去重写入。计划视图显式选择进度字段。信件正文、工具结果和执行指令留在相应历史与快照中。
