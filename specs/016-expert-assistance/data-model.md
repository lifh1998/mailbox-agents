# 实体与生命周期

- 根任务计入正式工作状态。按 kind 区分 message、inbox、summary 和 assistance 等工作项。仅正式分工用于计划交付，助手不可成为新的 Leader 分工。
- assistance_requests 绑定来源执行项、回复、工具调用、目标、申请内容、助手、截止时间、结果和续接轮次。状态从等待到已应答或取消。按原工作项和调用幂等。
- waiting_assistance 阻止同一角色处理另一份普通分工，助手使用短期独立地址。原请求恢复后以 assistance 续接。已提交审批、已确认信件与回执保留。
- 受控协作同根共享预算，同一发件角色、目标、原文与附件可在根任务内复用，禁止跨权限复用。受限附件不授予目标常规角色持久权限。


## 约束补充

| 表 | 主要约束 |
| --- | --- |
| jobs | 正式分工仍为 inbox，助手类型为 assistance，根任务仅将协助失败视为内部结果。排队、超时和取消由原调度驱动处理 |
| assistance_requests | paused_turn_id 为主键，requester_job_id、reply_id 和 tool_call_id 联合唯一，resume_turn_id 唯一。helper_job_id 为空时可直接返回被阻止的结果 |
| execution_events | 记录申请、复用和结果。展示层按事件顺序投影，保留正式分工与辅助执行的关联 |

对同一根任务，重复复用和拒绝也计入总申请量。达到 max_requests 的两倍后不再向原专家提供申请工具。主题相同但附件、用户或角色不同不得复用。协助不会开放目标角色的普通收信授权，结束后不再对临时地址授权。
