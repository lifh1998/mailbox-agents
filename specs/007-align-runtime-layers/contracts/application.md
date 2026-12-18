# 应用契约

业务使用 core.AgentRole 与 core.MemberRegistration 注册能力，通过 service.TeamApp 在应用层装配。保留 service.create_team_service、service.ConversationService、api.create_app 和 api.app。原请求、查询、事件、取消端点及消息字段继续有效。请求冲突返回 409，任务越权或不存在返回 404。

默认运行时使用 AgentScope。需替换执行端的调用方可以组合会话用例、查询、事件和自定义 JobRuntime。调用者传入的存储和模型由调用者释放。受理事务与执行调度之间的通知保持异步，写事务内不等待模型或网络。

具体外部资源只在启动装配处创建。会话受理、查询与订阅只依赖内核契约。数据库和网络客户端仅由驱动及部署资源模块管理，路由只负责传输协议。
