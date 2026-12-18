# 数据模型

## 工作与执行轮次

Job 以 job_id 唯一，root_job_id 指向根任务。actor_session_key 关联角色快照，kind、原始输入和 inbox_seq 在续办期间不变。resume_kind 为空或 approval、clarification。新建工作从 queued 进入 running，暂停时进入 waiting_approval 或 waiting_user_input。每次接受用户输入后回到 queued，更新 turn_id 并重置 attempts。故障重试沿用本轮 turn_id。原消息重放取首个暂停轮次，其他输入重放取各自的受理轮次。

## 交互

Interaction 以 job_id 关联工作，根任务和角色从该工作读取。conversation_id、reply_id、tool_call_id 联合唯一。每工作最多一个 pending。kind 为 approval 或 clarification。request_json 保存工具名和原始参数，response_json 保存用户决定或答案。status 只能从 pending 变为 resolved 或 cancelled。记录创建和处理时间。paused_turn_id 对应提问轮次，turn_id 对应接受后的执行轮次，request_id 按会话和类型去重。

effect_started_at 表示已准备发出外部写入，缺失可核实结果时禁止重发。effect_committed_at 表示同一数据库事务内确认的本地提交。投递回信不会设置这项提交凭据。

## 操作

OperationScope 供两种分工继承，查询为空，target 指定单目标，targets 指定同成员独立操作列表。batch_operation 将每个目标转换为工具、参数和资源标识。同一分工内每个位置有稳定且不同的调用编号。每项都对应独立回执，整体未完全成功时不解锁需要全部成功的步骤。
