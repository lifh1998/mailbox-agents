# 013 用户工作空间验收

## 本地执行

在项目虚拟环境中另行安装 `requirements-sandbox.txt`，然后运行下面的命令。测试使用临时数据库、脚本模型和独立 MCP 进程。

```bash
python -B -X utf8 -m unittest discover -s tests
node tests/session_switch.mjs
python -m pip check
```

## 回归结果
2026-12-19 Python 共 255 项，254 项通过，仅未配置 TEST_REDIS_URL 的 Redis 双客户端集成用例跳过。Node 模拟 DOM 和网络的 2 项测试通过。依赖检查通过。

- [身份隔离](../../tests/test_user_scope.py)和[工作空间 API](../../tests/test_workspace_api.py)覆盖两个同名会话、审批、取消、日志、重连、跨用户访问、101 份文件翻页、失效文件和中文名下载。
- [存储与配额](../../tests/test_workspace_storage.py)验证旧库迁移、四级授权、LRU、受保护文件、提交失败回滚和双连接抢占剩余额度。
- [工具审批](../../tests/test_workspace_tools.py)验证写入、跨轮审批、拒绝共享、收藏、日志脱敏及配额不足时不删除已有原件。
- [Plan](../../tests/test_plan_workspace.py)验证各阶段可见动作与实际工具集一致。[沙箱](../../tests/test_sandbox.py)运行真实 pandas，覆盖环境隔离、超时、取消、异常脱敏和资源上限。
- 额外使用真实 TeamApp、WASI、pandas 和脚本模型执行对话。私有输入 1 与 2 求和为 3，审批后同用户第二会话可以读取报告，另一用户不可见。

## 手动体验
参考[工作空间示例](../../docs/workspaces.md)。
