# 016 任务清单

## 准备与基础
- [X] T001 审阅 specs/016-expert-assistance/ 下的需求、计划、契约及云端边界。
- [X] T002 在 core/domain/、core/ports/ 定义协作策略、请求回执和驱动契约。

## US4 数据库与宿主
- [X] T003 [P] [US4] 在 core/adapters/postgres/ 落地原生 PostgreSQL 事务、租约、历史和全部持久化仓库。
- [X] T004 [P] [US4] 更换 bootstrap/、api/ 与 config.py 的驱动装配，迁移 tests/support/ 与存储回归。

## US1 动态协助
- [X] T005 [P] [US1] 在 core/agents/、core/runtime/、core/team/ 接入 SDK 局部中断、恢复与自动交付。
- [X] T006 [P] [US1] 在 core/adapters/postgres/ 加入同根协助请求、幂等交付及在途复用。

## US2 授权
- [X] T007 [US2] 验证 core/runtime/ 的临时身份、工具白名单、附件与执行上限。
- [X] T008 [US2] 验证 core/domain/ 及存储层的授权、预算及依赖环处理。

## US3 恢复与展示
- [X] T009 [US3] 在 tests/ 验证超时、重启、租约、并发与取消。
- [X] T010 [US3] 在 core/session/ 和 web/ 增加协助视图、历史展示，覆盖 Plan 与 ReAct。

## US5 云端
- [X] T011 [P] [US5] 在 deploy/ 和根目录提供环境安装、GitHub 更新、Compose 部署及验收入口。
- [X] T012 [US5] 在目标 ECS 运行真实 PostgreSQL、Redis 和脚本模型回归，记录验证范围。

## 收尾
- [X] T013 更新 docs/、README 与验收记录，核对发布内容后用中文提交并推送。
## 顺序
契约先行，驱动、SDK、部署并行。存储主干稳定后合入协助仓库，全量验收后发布。
