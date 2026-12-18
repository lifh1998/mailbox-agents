# Implementation Plan · 010 目录与依赖边界
## Summary
按稳定职责设置内核包，模块内部再按功能分组。公开 SDK、服务接口与旧存储入口保持不变。使用组合分离执行事件、数据操作和任务结算。
## Technical Context
Python 3.11、AgentScope 2、Pydantic、SQLite、unittest。保持现有依赖、接口、持久化协议、异步生命周期和启动方式。脚本模型与本地 MCP 验证。
## Constitution Check
仓库章程尚为模板。保留现有分层测试与兼容契约并增加依赖方向验证。禁止由内核引用船厂业务。事务中不等待外部响应。设计前后检查一致。
## Project Structure
core/domain 放业务无关的状态与规则。core/ports 放协议，core/schemas.py 保留公开数据契约。core/session 提供会话用例。core/agents 管理 SDK 配置、上下文、信箱、工具与断点。core/runtime 调度执行。core/team 装配成员，strategies 集中选择模式、ReAct、Plan、批次和交付。core/adapters 提供存储及总线。外层服务、路由、应用启动、业务接入独立。
## Complexity Tracking
公开对象直接导出。新代码只引用定义模块。旧 SQLite 与总线入口单向兼容。复用单连接、单事务和原有租约校验，避免增加新的依赖注入框架或额外队列。
