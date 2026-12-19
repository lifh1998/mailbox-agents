# 012 验收记录

## 复现命令

在仓库根目录使用项目虚拟环境，执行以下命令。测试使用本地脚本模型和临时库，不需要线上模型密钥。

```bash
python -B -X utf8 -m unittest tests.test_artifact_runtime tests.test_artifact_mail tests.test_artifact_store tests.test_result_query
python -B -X utf8 -m unittest discover -s tests
node tests/session_switch.mjs
```

| 验收目标 | 观察结果 |
| --- | --- |
| [US1 原始回执和审批](../../tests/test_artifact_runtime.py) | 超出 SDK 单次限制的返回保持可解析的短预览。写入审批后重启恢复，只写一次。核验读取原文，翻页工具不替代查询凭据 |
| [US2 全量统计](../../tests/test_result_query.py) | 可读取第 10,001 条尾行，最大延期为 45 天，分页在聚合后执行。搜索、嵌套、非法字段和超宽行均有回归 |
| [US3 授权与转交](../../tests/test_artifact_mail.py) | Leader 收信后可分析。Plan 中仅显式选取的直接依赖传递原件。无权角色看不到目录，重启和压缩不影响授权 |
| [文件生命周期](../../tests/test_artifact_store.py) | 同调用并发写入只登记一份。取消、断点、过期、篡改、旧文件清理和跨会话拒绝均已验证 |

2026-12-19 全量测试共 219 项，218 项通过，1 项真实 Redis 集成测试因未配置 TEST_REDIS_URL 跳过。Node 会话切换通过。用脚本模型及独立的船厂 MCP 另跑两轮，第一轮获得 570 字节物料结果，第二轮只调用 query_result，确认 PLATE-08 缺口 8 块。复现步骤见[使用手册](../../docs/artifacts.md)。

## 边界
本次使用脚本模型验证工具参数、状态与权限，不衡量在线模型选择工具的准确率。默认驱动在本地保存文本与 JSON，未启用任意代码执行或通用文件系统访问。
