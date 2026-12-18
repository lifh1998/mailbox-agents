# 007 任务清单

## 第一阶段 · 准备
- [X] T001 核对 service/service.py、core/runtime/、api/routes.py 与 tests/ 的既有依赖及恢复边界。

## 第二阶段 · 基础
- [X] T002 在 tests/test_architecture.py 建立受理替身、依赖与资源关闭的自动校验。
- [X] T003 在 core/runtime/jobs.py、ports.py、storage.py 分离任务和存储契约，参见 data-model.md。

## 第三阶段 · US1 会话用例（P1，最小交付）
独立验证使用替身驱动受理和冲突操作，旧接口仍可调用。
- [X] T004 [US1] 将执行组装与断点适配提取至 core/orchestration/engine.py 和 snapshots.py，成员配置策略归入 core/team/execution.py。
- [X] T005 [US1] 将 service/service.py 拆分为 service/conversation.py、queries.py、events.py，保留默认装配入口。
- [X] T006 [US1] 在 tests/test_jobs.py、test_team.py 和 test_runner.py 使用明确的运行时入口，验证请求、断点与并发。
- [X] T013 [US1] 在 service/team.py 和 service/service.py 保留团队及应用装配。框架机制归入 core，禁止内核依赖外层服务。
- [X] T014 [US1] 在 core/runtime/ 的 bus.py、storage.py、base.py 和 history.py 提取总线、存储与日志的通用操作及接口，在 tests/test_runtime_contracts.py 交叉验证不同实现。

## 第四阶段 · US2 基础设施（P1）
独立验证存储回滚、旧库和启动失败清理。
- [X] T007 [P] [US2] 将 SQLite、历史和计划实现移入 core/adapters/sqlite/，拆出建表和连接职责，保留事务边界。
- [X] T008 [P] [US2] 将总线实现迁移至 core/adapters/bus/，项目模型配置迁至 service/llm/，更新 tests/evals/ 的入口。
- [X] T009 [US2] 在 api/app.py 和 api/routes.py 分离应用工厂、生命周期和协议路由，保持 contracts/application.md 中的接口。

## 第五阶段 · US3 自动约束（P2）
独立验证越层导入和文档中的启动示例。
- [X] T010 [US3] 运行 tests/test_architecture.py 并验证旧接口及冷启动，修复不符合约定的依赖。
- [X] T011 [P] [US3] 在 README.md 说明目录、依赖与扩展路径。

## 第六阶段 · 验收
- [X] T012 全量执行 tests，验证 HTTP 与旧库兼容，将结果写入 specs/007-align-runtime-layers/quickstart.md。

T001 → T002/T003 → US1 → US2 → US3 → 验收。基础契约稳定后可独立进行 T007 与 T008。
