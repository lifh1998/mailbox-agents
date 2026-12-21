# 运行时契约

CommunicationPolicy 默认关闭。controlled 指定 routes 以及 max_requests=8、max_depth=1、timeout_seconds=60 和 max_iterations=6。稳定角色 ID 与界面展示名分离。
request_assistance(agent, objective, attachments) 只接受目标角色、必要说明和显式结果编号。结果 status 为 completed、blocked 或 failed，正文不超过 4000 字符。内部等待不得响应用户 answer、decision。只有当前任务被授权的附件允许传入。

存储接口包括 park_assistance、finish_assistance、assistance_result、assistance_available，处理时检查租约、权限、来源和重复请求。宿主注入数据库工厂。PostgreSQL 默认 schema 为 mailbox，测试使用独立随机前缀。


## 外部接入

- TeamApp 通过 communication 切换模式。MemberRegistration.assistance_tools 只列允许的业务查询工具名。批量写入任务不装配协助工具。
- 请求被识别为 SDK 外部工具暂停，服务器使用 assistance_requests 和原 reply_id、tool_call_id 恢复。原执行项进入 waiting_assistance，重新排队取得新的 turn_id。
- 根任务的 assistance 列表包含 requester_job_id、requester、helper、step_id、assignment_no、status 和 reused。等待状态只在展示层标注，不增加计划节点。协助正文保留在授权会话的执行日志。
- 宿主读取 TEAM_DATABASE_URL、TEAM_DATABASE_SCHEMA 和可选 TEAM_NAMESPACE。替换适配器时使用 create_app(storage_factory=...) 或向 TeamApp.open 直接传入实现。驱动不应将底层连接暴露给编排策略。
