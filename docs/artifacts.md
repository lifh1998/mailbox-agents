# 大结果、信箱附件与只读分析

[返回首页](../README.md) · [信箱时序](architecture.md) · [执行模式](execution.md) · [审批核验](interactions.md)

假设生产调度员查到 10,001 张工单，最后一行的延期时间最长。把结果截成前几千行再交给模型，可能丢掉这条记录。Mailbox Agents 在 AgentScope 裁剪工具输出之前保存完整文本，模型用短预览了解结构，再对原快照查询。

## 一份快照怎样跨角色使用

```mermaid
sequenceDiagram
    participant E as 专家 Agent
    participant S as 结果存储
    participant M as 持久化信箱
    participant L as Leader
    E->>S: 保存完整工具结果
    S-->>E: 结果 ID、时间、列和预览
    E->>M: 回信时在 attachments 指定结果
    M->>L: 确认收信后授予读取权限
    L->>S: query_result 统计全部记录
    S-->>L: 聚合结果和匹配数量
    L->>S: 下一轮按相同 ID 复查
    S-->>L: 返回同一时刻的快照
```

- 同一会话内，生成结果的角色自动可读。专家在 `report_to_leader` 或 `ask_leader` 附带 `attachments` 时，Leader 确认收信后才有读取权限。仅将 ID 写入正文不会授权。
- Leader 可用 `ask_expert` 转交已获授权的附件。Plan 中，`attachments` 引用已知 ID，`attachment_steps` 请求转交直接前置步骤实际收到的附件。只有 `depends_on` 的步骤收到结论文字。每封信合计最多 8 个不同 ID。
- 角色有可读结果时，系统才装配两个只读工具，并在模型输入中列出最近 12 份可见快照的编号、来源工具、大小和时间。重启和摘要不会重置访问权。旧快照代表当时的数据，用户要求最新进度或库存时应重新查业务工具。

## 如何体验

默认的船厂样例很小。可在项目根目录用一个临时 PowerShell 窗口降低分流阈值，在独立数据库上启动演示。需要已配置百炼密钥，模型调用会计费。

```powershell
$env:TEAM_DB = ".demo-data/artifact-demo.sqlite3"
$env:TEAM_ARTIFACT_INLINE_BYTES = "256"
.\.venv\Scripts\python.exe main.py --port 8012
```

打开 [本地演示](http://127.0.0.1:8012/)，选 ReAct，依次发送两轮请求。

1. 请让物料管理员查询 WO-2401 的物料状态，通过回信附件把这次工具的完整结果快照交给 Leader。
2. 沿用上一轮附件，不重新查库存。筛选 shortage 大于 0 的物料，按缺口降序展示物料编码、缺口和单位。

打开「执行日志」查看快照预览、回信和后续读取调用。初始库存下应能查到 PLATE-08 缺少 8 块。模型可能采用不同的合理策略。可用[离线测试](../tests/test_artifact_runtime.py)稳定复现尾行读取、脱敏、原件核验和重启后的复用。

## 两个只读工具

这些是提供给 Agent 的内置工具。下面是调用参数示例，`result_id` 要替换为当前可见的真实编号。

### read_result

```json
{
  "result_id": "res_0123456789abcdef0123456789abcdef",
  "path": "materials",
  "fields": ["material_code", "shortage", "unit"],
  "search": "PLATE-08",
  "offset": 0,
  "limit": 20
}
```

文本按行、数组按记录分页。搜索按字面匹配。点路径可以定位对象字段和数组下标，如 `materials.0`。根对象只有一个数组时可自动定位。遇到超宽行可以选取更少的列，或指定 `path="$"` 按字符读取经过掩码的文本。用响应中的 `unit` 判断分页单位，用 `next_offset` 继续，空值表示结束。

### query_result

```json
{
  "result_id": "res_0123456789abcdef0123456789abcdef",
  "filters": [{"field": "days", "operator": "gt", "value": 10}],
  "group_by": ["project"],
  "metrics": [{"function": "count"}, {"function": "max", "field": "days"}],
  "order_by": "max_days",
  "descending": true,
  "limit": 5
}
```

对对象数组依次进行过滤、分组聚合、排序和分页。上例返回延期超过 10 天的记录中，最大延期天数排在前五的项目。结果中的 `matched` 表示聚合前的匹配数量，`total_rows` 是分页前的输出行数。重复键、非有限数等无法可靠解析的 JSON 只能按文本读取。

| 能力 | 限制 |
| --- | --- |
| 过滤 | `eq`、`ne`、`lt`、`lte`、`gt`、`gte`、`contains`，最多 16 项，同时满足 |
| 聚合 | `count`、`sum`、`avg`、`min`、`max`，最多 16 项。无字段的 count 统计行数 |
| 分页 | 默认 20，最多 100 行或 4,000 个字符。按约 6,000 字符的输出预算提前分页 |
| 执行 | 两个查询工具只支持固定操作。复杂分析可单独使用[隔离计算工具](workspaces.md)，不接受宿主机路径 |

## 存储与生命周期

[宿主配置](../config.py)与[资源装配](../bootstrap/resources.py)支持以下环境变量。重启应用后生效。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `TEAM_ARTIFACT_DIR` | 数据库旁的 `<库文件名>.artifacts/` | 自定义父目录时，按数据库的绝对路径标识划分子目录 |
| `TEAM_ARTIFACT_INLINE_BYTES` | 65536 | 文本超过阈值时分流。即使尚未达到字节阈值，触及 SDK 的单次工具结果上限也提前处理 |
| `TEAM_ARTIFACT_MAX_BYTES` | 16777216 | 单份原件最多 16 MiB，超过时明确报错 |
| `TEAM_ARTIFACT_TTL_SECONDS` | 604800 | 默认保留 7 天。等待审批等未结束任务仍受保护 |
| `TEAM_ARTIFACT_READ_LIMIT` | 32 | 每个根任务的各角色共用读取和统计次数，进入查询工具后即使查询失败也计入限额 |

SQLite 只为大结果登记索引、归属、信件授权和用量，原件由[本地文件后端](../core/adapters/artifacts.py)保存。写文件采用临时文件和原子发布，登记前复核执行权。核验读取时核对大小、摘要和调用标识。程序核验不占模型的读取次数，辅助查询结果不能替代原业务回执。

运行时启动及每小时清理到期结果。已被活动任务引用、收藏或受业务规则保护的文件免于压力回收。普通历史结果在配额紧张时可能早于七天被回收，具体顺序见[空间清理策略](workspaces.md)。文件缺失、过期、损坏或无权限时返回错误，历史日志中的预览不会随原件一起删除。

原件可能含敏感业务数据，默认按 UTF-8 明文保存在本机。预览及读取只对常见凭据字段做掩码。请限制目录访问权限，将数据库和原件一起备份，不要将结果目录挂到静态站点。如需替换存储，实现 [ArtifactBackend](../core/ports/artifacts.py)，通过 `SQLiteStorage(path, artifact_backend=...)` 注入，每个数据库使用独立命名空间。

目前面向纯文本与 JSON。超限混合媒体不作文本分析，工具应返回受控引用。数据源仍需先返回完整内容，每次统计也需要在工作线程中解析快照。大于存储上限的数据应优先在数据源分页或聚合。

## 开发入口

| 修改目标 | 对应代码 |
| --- | --- |
| 捕获工具原件、生成预览和动态工具目录 | [ArtifactMiddleware](../core/agents/artifacts.py) |
| 控制可见范围、重放去重与过期清理 | [SQLiteArtifactStore](../core/adapters/sqlite/artifacts.py) |
| 输入校验和全量计算 | [ResultDocument](../core/domain/result_query.py) |
| 读取与查询工具、掩码和配额 | [result_tools](../core/agents/tools/results.py) |
| 分工、回信、计划步骤和原始证据 | [信箱](../core/agents/mailbox/tools.py)、[计划](../core/domain/plan.py)、[核验](../core/agents/mailbox/evidence.py) |
