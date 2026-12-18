# Implementation Plan: 通用 Team 框架

## Summary

框架集中在 study_assistant/core。默认服务以空成员 Team 启动。成员能力由 Markdown 元数据和工具注册提供。学习计划仅保留为隔离的测试数据和历史数据库。

## Technical Context

Python 3.11+、AgentScope 2.0.13、FastAPI、SQLite、内存或 Redis 总线。继续使用任务限制、会话快照、请求去重和 SSE。成员通过实际回信交接继续执行的权利，业务审批由原角色恢复。

## Constitution Check

项目宪章是占位模板。兼容现有 HTTP 提问、澄清、审批和停止接口，默认采用独立数据文件隔离历史学习业务。

## Project Structure

core 下包括 team、mailbox、tools、orchestration、runtime、service 和通信模型。API 与页面是可运行外壳。测试放置示例成员和已持久化的旧数据场景。

## Verification

运行全套自动化测试。验证中立入口、成员描述注入、成员发问续办、审批原角色恢复和禁用未获授权的工具。
