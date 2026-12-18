# 本地验收
在项目根目录运行 .venv/Scripts/python.exe -B -X utf8 -m unittest tests.test_architecture，检查依赖、导入、公开对象和会话装配。再运行 .venv/Scripts/python.exe -B -X utf8 -m unittest discover -s tests。使用临时库和本地 MCP 子进程。未提供 TEST_REDIS_URL 时只跳过外部 Redis 集成。
