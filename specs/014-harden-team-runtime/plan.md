# 014 实施计划

## 目标与技术背景

在现有 Python 3.11、AgentScope、SQLite 和 WASI 适配层上修复六项问题。保留 HTTP/SSE 及脚本入口，无新增依赖。优先落实回信和本地审批事务边界，随后验证资源治理和跨版本恢复。

## 分层检查

项目宪章未定义额外约束。沿用 tests/test_architecture.py 的依赖约束，核心层不得引用宿主或业务。事务仅在 SQLite 适配器中操作底层连接。领域判定与执行引擎共用，工具使用端口，单个数据库事务内不等待模型或文件 I/O。

## 代码结构

- core/domain、core/runtime、core/adapters/sqlite 统一回信判定。core/session 通过读接口获取有界的任务窗口。
- core/agents 识别本地文件动作。core/adapters/sqlite 将变更与交互效果凭据原子提交，恢复时验证原调用。
- core/team 和存储适配层管理角色身份绑定，沿用显示名对话和计划输入。
- core/ports/sandbox 与计算适配器在读取前预订名额。文件配额策略按用途隔离内部回执。

## 复杂度与验收

复用现有分层。设计后复核不新增跨层依赖。保留单库事务、断点与执行租约。用临时数据库、脚本模型及真实 Wasmtime 跑离线回归。
