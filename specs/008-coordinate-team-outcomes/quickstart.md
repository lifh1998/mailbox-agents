# 本地验收

从项目根目录使用现有 Python 3.11 虚拟环境。无需模型密钥、线上实例或业务数据库。

1. 运行 `.venv/Scripts/python.exe -B -X utf8 -m unittest tests.test_coordination -v`，核验进度重建、换编号、必要续件、状态分离和恢复。
2. 运行 `.venv/Scripts/python.exe -B -X utf8 -m unittest tests.test_operation_batch -v`，使用脚本模型和独立 MCP 回放 WO-2403 的两项拒绝、改量批准及主动复查，并检查计划分支。按 [SC-001 至 SC-004](spec.md) 比对分工、回执、用户可见内容和库存。
3. 运行 `.venv/Scripts/python.exe -B -X utf8 -m unittest discover -s tests`。真实 Redis 集成项依赖 TEST_REDIS_URL，未配置时跳过。不要调用在线评估入口。
