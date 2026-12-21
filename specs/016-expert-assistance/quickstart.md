# 016 云端验收

## 运行

准备已配置 Docker Compose 的主机后，在源码根目录执行 `bash deploy.sh verify`。脚本构建当前版本，在独立 Compose 项目中运行测试。验收使用单独的数据库服务、Redis、网络和命名卷，各用例另分配独立 schema。无需真实模型凭据。详见[部署指南](../../docs/deployment.md)和[本地回归说明](../../docs/testing.md)。

## 验收矩阵

| 场景 | 证据 |
| --- | --- |
| 默认关闭、路由冻结、无效预算和依赖环 | [策略测试](../../tests/test_assistance_policy.py) |
| Plan、ReAct 和自动模式的单层协助，错误目标及撤权 | [AgentScope 执行回归](../../tests/test_assistance_sdk.py) |
| 幂等复用、租约失效、跨连接接管、附件权限、超时、取消、反向依赖 | [存储回归](../../tests/test_assistance_storage.py) |
| 页面重连、等待与复用、按双方过滤日志 | [快照](../../tests/test_assistance_view.py)与[前端回归](../../tests/session_switch.mjs) |
| 真实船厂查询及越权写入尝试 | [脚本模型与 MCP](../../tests/test_shipyard_assistance.py) |
| 可替换存储工厂、独立数据库和多客户端事件 | [架构检查](../../tests/test_architecture.py)及[并发测试](../../tests/test_multiworker.py) |

## 在线只读验收

在同一台 ECS 的正式应用使用授权的百炼模型，仅提交一次请求。Leader 只分派一份正式工作给生产调度员。生产调度员检查 WO-2401 工序并请求物料管理员只读补查，收到协助后向 Leader 交付。结果为已完成 3/5 道工序，坡口尺寸与质检签字待确认，PLATE-08 需求 36 块、可用 28 块、缺 8 块。正式任务成功，协助已完成，无审批、预留或业务写入。

实测中，临时专家首次尝试省略工具前缀，被 SDK 拒绝，随后自行纠正并获得真实查询结果。此后配置中动态列出准入工具的完整名称，重新执行离线测试，未追加付费请求。该观察不能证明任何模型都会选择同样的路径。


## 云端回归结果

2026-12-21，在目标 ECS 使用独立的 Compose 项目运行最终回归。Python 343 项、前端 3 项全部通过，无跳过。回归使用 PostgreSQL 17.12、Redis 7.4.12、AgentScope、船厂 MCP 和 WASI，模型使用脚本替身。验收结束后自动清理测试容器，正式应用保留上述只读会话。
