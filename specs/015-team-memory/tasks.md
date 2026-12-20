# 015 实施与验收任务

## 准备
- [X] T001 核对 specs/015-team-memory/spec.md 和 plan.md，冻结权限与生命周期选择。
## 基础
- [X] T002 在 core/domain/memory.py 和 core/ports/memory.py 定义值对象与权限、持久化和向量端口。
- [X] T003 更新 tests/test_architecture.py 和 core/__init__.py，约束模块依赖及公开导入。
## US1 显式管理
- [X] T004 [P] [US1] 在 core/adapters/sqlite/memory.py 实现身份隔离、版本、过期、去重和遗忘水位，在 tests/test_memory_storage.py 验证。
- [X] T005 [P] [US1] 在 core/memory/ 实现绑定会话、审批预览与策略，添加测试。
- [X] T006 [P] [US1] 在 core/agents/tools/、core/team/、core/runtime/turn.py 接入四个工具并隔离日志及证据，验证批准、拒绝、失效和重启。
## US2 按需检索
- [X] T007 [P] [US2] 在 core/memory/ 实现有界混合检索与预算，在 tests/test_memory_service.py 验证排序和降级。
- [X] T008 [P] [US2] 在 core/agents/context/、core/team/strategies/ 注入记忆并测试模式与角色差异。
## US3 自动提取
- [X] T009 [P] [US3] 在 core/adapters/sqlite/ 实现成功任务原子登记、领取与失败重试，验证跨连接竞争。
- [X] T010 [P] [US3] 在 core/agents/memory_extractor.py 通过无状态 Agent 和回执提取有来源的候选，测试伪造、敏感材料和作用域。
- [X] T011 [P] [US3] 在 core/runtime/memory_worker.py 实现取消、超时和失败隔离，并添加消费者测试。
## US4 生命周期
- [X] T012 [US4] 在 core/team/app.py、core/runtime/、bootstrap/ 和 config.py 接入可选配置，验证默认关闭和跨会话行为。
## 收尾
- [X] T013 更新 README.md、docs/ 和 specs/015-team-memory/quickstart.md。执行离线全量、前端及依赖检查。

## 顺序与并行
T001 确认契约后完成 T002、T003。按存储、内核服务、Agent 工具、提取消费者四条路径并行，路径内依次交付。T012 集成，T013 复核后交付。
