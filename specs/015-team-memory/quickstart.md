# 015 跨会话记忆验收

在项目根目录激活虚拟环境。以下回归命令使用临时数据库和脚本模型。需要可用的本地 MCP 子进程和[可选 WASI 依赖](../../requirements-sandbox.txt)。真实 Redis 集成用例读取 TEST_REDIS_URL。

```bash
python -B -X utf8 -m unittest discover -s tests -p "test_memory*.py"
python -B -X utf8 -m unittest discover -s tests
node tests/session_switch.mjs
python -m pip check
```

## 按风险验证

| 验收范围 | 检查项 |
| --- | --- |
| [存储及并发](../../tests/test_memory_storage.py) | 同名会话分属不同用户。稳定角色改名仍可读原记忆。旧任务晚到、令牌超期、双连接竞争、遗忘和版本冲突。 |
| [服务与检索](../../tests/test_memory_service.py) | 角色可见范围、编号精确匹配、令牌上限、敏感输入、可替换向量化、计数期间删除。 |
| [审批与模式](../../tests/test_memory_tools.py) | 批准前重开数据库，拒绝变更，并发更新使旧预览失效。核对自动、ReAct、Plan 的读写范围，避免与业务审批混用。 |
| [后台消费者](../../tests/test_memory_worker.py) | 只从当前来源提取，拒绝伪造片段，历史事件由回执决定，单次最多 8 条。验证超时和停机回收。 |
| [运行生命周期](../../tests/test_memory_lifecycle.py) | 默认关闭无额外提取。提取阻塞时继续提问，关闭再启动后领取原工作，跨会话召回，关闭不清库。 |

## 接口联调

通过 FastAPI TestClient 和真实 AgentScope 执行循环使用脚本模型测试。alice 在 one 发起共享偏好写入。收到审批卡后关闭服务，以同一临时数据库重新启动。批准后在 two 发出查询，alice 收到偏好，bob 在同名会话未收到。后台提取关闭，确认该结果来自已批准的操作。

使用在线模型手测可参考[逐轮示例](../../docs/memory.md#先试手动保存)，会产生模型调用费用。本次离线验收验证系统行为，无法据此估计真实模型提取的准确率。

## 本次验收结果

2026-12-20，长期记忆共新增 35 项测试。最终 Python 全量回归共 315 项，314 项通过。1 项真实 Redis 双客户端集成测试因未设置 TEST_REDIS_URL 跳过。前端会话切换与隔离测试 2 项通过，依赖一致性检查通过。人工接口联调使用临时库，不触及用户已有会话。
