# Implementation Plan: 主动澄清与审批说明

002-agent-interactions · 2026-12-14 · [规格](spec.md)

## Summary

协调员用外部工具发问，执行器持久化等待状态，收到回答后由调度器恢复原回复。审批断点由单独的只读文案角色配标题与短说明。

## Technical Context

Python 3.11+，AgentScope 2.0.13，FastAPI，SQLite，内存或 Redis 事件总线，原生浏览器表单。复用后台调度、会话快照和 SSE。等待用户期间释放 worker；文案生成限时。用 unittest、脚本模型及浏览器交互验收。

## Constitution Check

项目宪章仍为占位模板。设计前后核对现有持久任务契约、跨进程写事务、取消与旧数据兼容，均可沿用。

## Project Structure

- study_assistant/tools/ask_user.py 定义澄清协议，team/agents 负责协调员授权与提示。
- runtime 负责事务、排队与取消，orchestration 处理暂停、恢复、说明生成。
- service 和 api 暴露快照与提交，web 负责呈现，tests 覆盖行为。
- 同目录提供 research.md、data-model.md、contracts/interactions.md、quickstart.md、tasks.md。
