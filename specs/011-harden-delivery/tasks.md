# 011 开发任务
## 准备
- [X] T001 检查 specs/011-harden-delivery/spec.md 十项验收。
## 基础
- [X] T002 核对 specs/011-harden-delivery/contracts/delivery.md 与当前信件、工具和订阅协议。
## US1 交付
- [X] T003 [P] [US1] 在 core/agents/mailbox/ 和 core/domain/outcomes.py 落实缺凭据、混合工具和无需变更的规则，补测试。
- [X] T004 [P] [US1] 在 core/agents/continuation.py 和 shipyard/reservation.py 处理单项明确失败与重复资源，补测试。
## US2 协调
- [X] T005 [P] [US2] 在 core/team/strategies/react.py 和 core/adapters/sqlite/storage.py 实现编号和有界投信，补测试。
## US3 订阅
- [X] T006 [P] [US3] 在 web/app.js 与 core/session/events.py、core/adapters/bus/ 处理切换与重连，补测试。
## 综合验收
- [X] T007 更新 docs/ 并在 quickstart.md 记录全量回归。
## 执行顺序与依赖
T001、T002 后按模块并行，最后统一验收。
