# 013 任务
## 准备
- [X] T001 核对 specs/013-isolate-workspaces/spec.md 和演示身份限制。
## 基础
- [X] T002 确定 specs/013-isolate-workspaces/contracts/workspace.md 中的边界，保持旧会话兼容。
## US1 身份
- [X] T003 [P] [US1] 在 core/domain/identity.py、api/、web/ 实现用户切换和全部会话接口隔离。
## US2 文件
- [X] T004 [P] [US2] 扩展 core/domain/artifacts.py、core/ports/artifacts.py 及存储层权限。
- [X] T005 [US2] 在 core/agents/tools/ 实现按作用域列举和创建，接入信箱与审计。
## US3 计算
- [X] T006 [P] [US3] 用 core/ports/ 的计算协议隔离后端和资源限制，并补真实运行测试。
- [X] T007 [US3] 在 core/runtime/、core/team/ 和 bootstrap/ 接入计算，验证产物、预算和权限。
## US4 回收
- [X] T008 [US4] 在 core/adapters/sqlite/ 实现配额、保护与并发回收，并补测试。
## 集成
- [X] T009 更新 docs/ 和验收说明，运行新旧测试并检查发布范围。
## 顺序
按身份、存储、计算独立验证，再通过同一工作空间联调。
