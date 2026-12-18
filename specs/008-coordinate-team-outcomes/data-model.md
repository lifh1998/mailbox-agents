# 数据模型

- **Assignment** 表示成员收到的一封分工。Assignment.assignment_no 是同根、同成员内的正整数，旧信及计划步骤可省略。Assignment.review_required 是布尔值，缺省为假，表示结果交付后仍需决策。Assignment.target 为既有可选操作目标。计划沿用 step_id。
- **ExecutionContext** 仅含当前根任务的分工视图。ExecutionContext.assignments 按持久化顺序排列。未收到回信、等待审批、待补充、已完成、无需变更、受阻、失败和拒绝按实际交付区分。恢复时重建。投递与正式回信一对一，审批决定通过成员和 reply_id 关联。
- **ExecutionOutcome** 仅由程序创建。ExecutionOutcome.state 区分未申请、已拒绝、批准成功、批准失败及未确认。ExecutionOutcome.detail 为可选的公开展示文字。结果随 MemberReport 落库，原始调用仍在事件中。未知和缺失凭据不能转为成功。
- **转换** 分工发出后可进入审批等待，经用户决定后以回执收尾。拒绝不进入执行。预检拦截没有用户决定。待补充后投递新信，保留原来的回信。
