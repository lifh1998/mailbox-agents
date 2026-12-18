# 交互数据

- Clarification.question 为非空问题，Clarification.options 为零至六个带唯一 id 和 label 的候选。关联同一会话内的 reply_id、tool_call_id 和 root_job_id。
- Answer.kind 为 choice 或 text。Answer.value 去空白后长度 1 至 1500，选择时必须命中该题候选。一次调用只受理一个答案。
- Job.status 由 running 转 waiting_user_input，受理时原执行项结算并在原组创建 answer。恢复可能继续等待、完成或转入审批。停止时关闭对应断点。
- ApprovalCopy.title 最长 48 字，ApprovalCopy.summary 最长 180 字，均非空。与原审批回复关联，生成失败展示默认文案。
