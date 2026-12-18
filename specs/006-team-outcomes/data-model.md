# 协作对象与边界

- MemberReport.status 为 completed、no_change、need_information、blocked、failed 或系统专属 rejected。MemberReport.content 保存原回信。外部调用不能指定拒绝或已核验证明。
- Assignment.target 和 StepSpec.target 为可选的结构化目标，随当前分工持久化。业务方验证字段、类型、对象与单位。续件没有新目标时不沿用旧证明。
- Resolution.status 限于不产生写入的核验结论，Resolution.result 为业务方提供的明确说明，Resolution.call_id 引用当前成员、当前任务的成功工具结果。
- Step.outcome 记录业务交付状态，Step.resolution 为可选核验信息。已确认无需变更的步骤完成并传递结论；拒绝、失败、受阻只跳过相关依赖。未解决的问题保持 reviewing，补充后重新委派，恢复不重复发信。
- StatelessAgent 每次只拥有当前输入的副本，临时上下文不进入会话存储。TeamApp 定义业务成员、资源生命周期及审批展示。
