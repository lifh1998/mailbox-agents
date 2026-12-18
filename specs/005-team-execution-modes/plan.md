# Implementation Plan: 单会话单任务与执行模式

**Feature** 005-team-execution-modes · 2026-12-15 · [规格](spec.md)

## Summary

受理事务串行化同一会话的根任务。以根任务保存模式。Plan 模式使用独立的纯状态机、结构化模型决策与事务提交适配器，复用现有成员、信箱、AgentRunner、审批和租约。日志独立于 SSE 与模型上下文。

## Technical Context

Python 3.11、AgentScope 2、FastAPI、SQLite WAL、可选 Redis、原生 JS。单机 SQLite 可多连接，船厂 MCP 样例仍为单 worker。测试使用 unittest、模拟模型、临时数据库和浏览器。模型调用期间不持有写事务。质量要求包括显式类型和模块边界、无业务关键词路由、旧库兼容、有界计划和幂等恢复。

## Constitution Check

仓库宪章为模板，未定义额外门槛。设计前后检查通过。保持业务和框架分离，使用已有依赖和接口。

## Project Structure

- core/planning/ 放置数据模型、状态转换与模型策略
- core/runtime/ 放置事务存储、执行日志和所有权检查
- core/team/ 选择 Leader 的策略和工具
- service/、api/ 提供受理、视图和协议
- web/ 独立模式与日志组件
- tests/ 领域、集成、并发与恢复测试
- specs/005-team-execution-modes/ 规格、调研、契约与验收

## Complexity Tracking

仅新增计划快照和事件记录。沿用 jobs 作为持久队列，模式不引入新的调度器或并行会话状态。
