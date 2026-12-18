# Implementation Plan · 009 连续交互
## Summary
让工作持有稳定身份，交互按工具调用归档。原执行项恢复后继续同一 SDK 回复。业务成员可在一次委派中依次执行明确目标。
## Technical Context
Python、AgentScope 2.0.13、SQLite、FastAPI、原生 JS、unittest、本机 MCP。离线验收，既有会话可读。
## Constitution Check
仓库章程为模板。遵循现有依赖边界，核心不引用船厂，服务不操作 SDK 内部状态。事务中无外部调用。设计前后检查一致。
## Project Structure
core/runtime 定义工作和交互，core/adapters/sqlite 持久化及租约，core/session 协调提交与查询，core/orchestration 适配 SDK 断点，core/mailbox、core/team、core/planning 传递目标和汇总。shipyard 描述具体写操作。api 与 web 传递调用身份。
## Complexity Tracking
复用同一调度循环、状态快照与事件总线。仅新增交互记录和必要的工作字段。无额外分工表或第二套调度器。
