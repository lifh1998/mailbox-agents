# Implementation Plan: 船厂工单与备料

## Summary

应用服务移到根目录 service/。船厂示例以独立的 MCP 子进程提供工单、BOM、库存和预留操作。Team 仍通过成员注册装配。

## Technical Context

Python、AgentScope MCP、FastAPI、STDIO、SQLite 任务状态。静态样例与可变预留都在 MCP 服务端进程内。明确单进程示例和重启重置的行为。用可重复的脚本模型验证审批，另以真实模型发布查询与审批请求。

## Constitution Check

宪章为占位模板。保持历史接口与数据库可访问，废弃目录只清理空目录和 Python 编译产物。

## Project Structure

根目录下 core 管 Agent 和任务执行，service 管会话与 Team 组装，api 提供 HTTP，shipyard 装配业务成员和 MCP，web 提供通用页面，llm 管理模型与凭证。
