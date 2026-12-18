# Implementation Plan · 分工进度与审批结果一致性

**Feature** 008-coordinate-team-outcomes · 2026-12-16 · [规格](spec.md)

## Summary

从根任务重建协调视图。纯操作批次按实际回执持续报告和收尾。显式后续工作、提问、混合分工和普通对话仍可由模型推进。审批回执在成员投信前规范化，计划和即时协作共用正式结果。

## Technical Context

- Python 3.11、AgentScope、Pydantic、SQLite。Windows 开发，共用现有运行器和租约。
- Team SDK、信箱与船厂示例。无需新依赖、外部模型、后台服务或数据库迁移。
- 以当前根任务的执行项为范围，一次读取，线性配对。不得按会话全量扫描、以文本猜测用户决定或跨根任务去重。
- 本地 unittest、脚本模型、独立 SQLite、独立 MCP。原案例中消除四项复核分工。

## Constitution Check

仓库章程仅有空白模板。设计前后均遵循现有依赖测试，内核不导入应用、船厂或 Web，业务展示由成员注册提供。无未决项。

## Project Structure

### Documentation (this feature)

[研究](research.md) · [数据模型](data-model.md) · [协作契约](contracts/team.md) · [验收](quickstart.md)

### Source Code (repository root)

- `core/outcomes.py`、`core/mailbox/` 负责回执核实、分工约束与正式投信。
- `core/team/`、`core/planning/` 接入运行中视图和纯操作收尾。计划依赖继续由 Plan 管理。
- `core/adapters/sqlite/storage.py` 仅补充可选分工元数据。应用服务和 HTTP 请求不变。
- `shipyard/` 提供已核实字段的展示。测试在 `tests/`。

## Complexity Tracking

无新表或常驻状态。复用已有事务、工具结果和历史记录，不引入额外裁判。
