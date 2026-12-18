# 实施计划 007 · 会话服务与内核运行时分层

2026-12-15 · 007-align-runtime-layers · [规格](spec.md)

## 概要与技术环境

单体 Python 3.11 项目，沿用 AgentScope、Pydantic、SQLite、FastAPI 与可选 Redis。仅调整职责和模块依赖，数据库表、HTTP 契约与模式策略保持不变。使用标准库协议、上下文管理器与 unittest，不增加依赖。

## 原则检查

项目章程仍为未填写的模板。设计前后检查业务隔离、事务完整、可替换运行时和最小改动。无需要新增的进程、容器或插件。

## 代码组织

- core/runtime 定义任务与依赖契约，core/orchestration 封装运行时及快照适配，core/team 负责成员策略。
- service/conversation.py、queries.py、events.py 管理会话受理、查询与事件对账。service/service.py 装配默认运行时，service/team.py 将成员资源、团队信息与应用生命周期组合为 TeamApp。
- core/adapters 提供内存总线、Redis 和 SQLite 驱动，service/resources.py 接入项目环境、凭据与具体资源，api 负责网页和路由，shipyard 只定义示例业务。
- tests 增加结构与端口测试，并保留既有并发、断点和审批验证。

参见[调研](research.md)、[对象](data-model.md)、[契约](contracts/application.md)和[验收](quickstart.md)。

## 复杂度

复用同一存储事务与总线协议。按职责定义有限的接口。总线和存储的稳定流程复用抽象基类。可变的资源与策略通过组合注入。
