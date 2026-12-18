# 接入和持久化契约

业务方使用 TeamApp 和 MemberRegistration 注册团队，Leader 始终内置。可选业务核验函数只读，输入来自当前分工目标和配对的成功工具回执。核验不能授予执行权。

report_to_leader(content, status) 缺省为 completed，兼容旧调用。ask_leader(question, progress) 表示 need_information。原有审批与澄清接口、作业状态、消息和事件分页接口保持有效。新增 resolve 日志用于追溯核验依据。计划进度允许 blocked、failed 和无需变更标记，旧快照未提供的字段按空值处理。

运行时对同一成员执行项只接受一封交付。拒绝优先，resolve 只能消费程序核实的当前回执。恢复沿用投信唯一键与已绑定快照。

新计划的每一步显式提供 depends_on。步骤补充时清空原有目标和证明，只有新的 supplement 可以传入新的完整目标。旧快照仍可缺少这些字段。审批恢复沿用原目标，保持工具边界。业务在成员工具工厂中决定本次开放的能力，只有读工具的分工无需装配审批工具。

澄清输入可省略 options 或使用 null。选项必须有非空 label，若不提供 id 则按原序生成稳定编号。校验后所有选项的编号和名称分别唯一，交付到页面的选项始终含 id 与 label。审批仍然只有同意和拒绝。
