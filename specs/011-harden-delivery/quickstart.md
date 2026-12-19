# 011 验收

| 要求 | 回归用例 | 预期 |
| --- | --- | --- |
| FR01、02、06 | [交付检查](../../tests/test_delivery_guard.py) | 缺凭据阻塞，混合调用只写一次，已达标不写入且可继续 |
| FR03、04 | [分工与预算](../../tests/test_delegation_limits.py) | 两个不同查询均收到，重放不扣减，争抢最后一个名额只投递一封，超限和部分交叠不投递 |
| FR05、07 | [库存竞争与批次](../../tests/test_operation_batch.py)、[断点](../../tests/test_interactions.py) | 库存不足仅影响相关项，未知结果只执行一次，大小写不同的同一资源不重复写入 |
| FR08 | [前端切换](../../tests/session_switch.mjs) | 读取期间不误发，失败恢复旧会话，迟到的请求不能覆盖新快照 |
| FR09、10 | [事件订阅](../../tests/test_subscriptions.py) | 慢连接单独重建快照，活跃连接不受缓存淘汰影响，丢失终态能通过对账恢复 |

执行前端行为测试用 `node tests/session_switch.mjs`。Redis 故障采用模拟网络，真实服务的双客户端测试需要配置 TEST_REDIS_URL。

在虚拟环境下运行 `python -B -m unittest discover -s tests`。重点复测相同专家两次查询、虚报预留、混合调用、审批后缺货与已达标预留。另验大小写相同资源、追问循环、切换会话、慢连接和丢失终态通知。

## 实测记录

2026-12-19 在 Python 3.11、AgentScope 2.0.13 和本地 STDIO MCP 上跑完 184 个用例，183 个通过，1 个真实 Redis 集成测试因未设置 TEST_REDIS_URL 跳过。Node.js 24 的会话切换测试通过，使用真实页面模块及模拟网络和 DOM。未使用真实在线模型。
