# 014 任务清单

## 准备
- [X] T001 核对 specs/014-harden-team-runtime/spec.md 与现有复现步骤。
## 基础
- [X] T002 核对 contracts/runtime.md 与 core/ports/、tests/test_architecture.py 的扩展边界。
## US1 信箱
- [X] T003 [P] [US1] 在 core/domain/jobs.py、core/runtime/engine.py 和 core/adapters/sqlite/inbox.py 共享判定，添加交错回信回归。
## US2 本地审批
- [X] T004 [P] [US2] 在 core/agents/tools/workspace.py、core/team/execution.py、core/adapters/sqlite/ 实现文件变更与审批回执同步提交，增加恢复测试。
## US3 身份
- [X] T005 [P] [US3] 在 core/team/ 和 core/adapters/sqlite/ 增加持久地址绑定，覆盖重启改名、同名冲突及访问权。
## US4 凭据
- [X] T006 [P] [US4] 在 core/adapters/sqlite/artifact_retention.py 与 artifacts.py 分离凭据计量，验证用户配额已满。
## US5 排队
- [X] T007 [P] [US5] 在 core/ports/sandbox.py、core/adapters/sandbox.py 和 core/agents/workspace.py 提前预订执行名额，覆盖取消与超时。
## US6 订阅
- [X] T008 [P] [US6] 在 core/session/queries.py、core/ports/session.py 与 core/adapters/sqlite/jobs.py 实现活动与近期任务查询，验证性能与对账。
## 交付
- [X] T009 更新 docs/ 和 specs/014-harden-team-runtime/quickstart.md，跑全量回归。

## 依赖
T001 与 T002 完成后各故事可并行。优先验证 T003 与 T004，全部故事通过后执行 T009。
