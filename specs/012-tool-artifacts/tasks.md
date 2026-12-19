# 012 开发任务
## 准备
- [X] T001 核对 specs/012-tool-artifacts/spec.md 与旧版大结果案例。
## 基础
- [X] T002 建立 specs/012-tool-artifacts/contracts/tools.md 中的读取与附件边界。
## US1 原件与证据
- [X] T003 [P] [US1] 在 core/ports/artifacts.py 与 core/adapters/ 中落实存储、授权与清理，补临时目录测试。
- [X] T004 [US1] 在 core/agents/artifacts.py、core/runtime/turn.py 和 core/agents/mailbox/evidence.py 接入原件与核验。
## US2 定向读取
- [X] T005 [P] [US2] 在 core/domain/result_query.py 实现可验证的确定性查询，补分页统计测试。
- [X] T006 [US2] 在 core/agents/tools/results.py 按需提供只读工具，限制累计读取。
## US3 信箱与复用
- [X] T007 [P] [US3] 在 core/agents/mailbox/tools.py、core/team/strategies/ 及 core/domain/plan.py 支持携带附件和跨轮读取。
## 综合验收
- [X] T008 在 tests/ 集成重放真实执行路径，更新 docs/ 和 quickstart.md。
## 执行顺序
独立开发存储、查询、信箱并统一集成，提交前验证全部场景。
