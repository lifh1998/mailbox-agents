# 大工具结果处理

[首页](../README.md) · [信箱与事件总线](architecture.md) · [工作空间](workspaces.md) · [Python 沙箱](sandbox.md) · [审批核验](interactions.md)

> 用户问「这批工单里，延期最久的是哪一张，延了几天？」

在[离线用例](../tests/features/test_workspace.py)中，前 10,000 条工单最多延期 8 天，第 10,001 条延期 45 天。只看开头会漏掉这张工单，把整张表放进每个 Agent 的上下文又浪费空间。

框架在 AgentScope 裁剪之前保存大结果的完整文本，给模型一份短预览。专家 Agent 可以按需查明细，Leader 可以对**同一份快照**做全量排序，复核最后一张工单是否延期最久。

快照固定了这次查询的时间和数据范围。追问「刚才那批」可以沿用已有结果。追问「现在还有多少库存」需要重新查询业务系统。如果数据源只返回第一页，快照也只覆盖这一页。

## 哪些结果会保存

[ArtifactMiddleware](../core/runtime/artifact_capture.py) 处理业务工具返回的内容。信箱、澄清、上下文压缩和文件类内置工具不参与这次分流，避免把一次分页读取又保存成一份新快照。

| 返回内容 | 处理方式 |
| --- | --- |
| 在内联字节和 SDK 单次工具结果预算内 | 正文直接交给 Agent，不生成快照 ID |
| 超过任一预算的普通文本或 JSON | 默认按角色私有保存。模型收到 `result_id`、工具名、时间、大小和标为 `partial` 的预览。预览最多展示前三条记录 |
| 已配置审批的工具返回超出预算的文本 | 保存为内部凭据，单独计量。即使用户文件空间已满，仍可在单件上限和可用磁盘范围内保存。模型只看到简短预览，凭据不能作为信箱附件 |
| 超出预算的中断结果或混合媒体 | 中断结果不保存为完整快照。混合媒体返回错误，建议源工具提供受控引用或纯文本 |
| 超过单件上限、配额不足或保存失败 | 工具报告无法核实完整结果。若涉及写操作，需先核查业务状态，不能因为缺少回执就重复写入 |

## 为什么通过信箱传附件

专家回信通常只需写结论和依据。Leader 要复查原表时，专家可以把结果 ID 放进 `attachments`。**信件传引用，收信动作决定谁能读**。这样只保存一份原件，收件角色可以按自己的问题取数，其他角色无须接收整张表。

```mermaid
sequenceDiagram
    participant E as 生产调度员
    participant S as 结果存储
    participant M as 持久化信箱
    participant L as Leader
    E->>S: 保存 10,001 张工单的查询结果
    S-->>E: 结果 ID、字段和预览
    E->>S: read_result 核对末行
    S-->>E: 末行延期 45 天
    E->>M: 运行时将最终答复与附件 ID 一起投递
    M-->>L: 交付回信
    L->>M: 运行时确认收信
    L->>S: query_result 按延期天数降序取首行
    S-->>L: 匹配 10,001 行，最大值为 45 天
```

- **投信**　正式专家通过[最终答复](interactions.md#回信和核验)的 `attachments` 或提问工具 `ask_requester` 附带结果。系统校验发件人能否读取、收件人是否在同一会话内，再用同一事务登记信件和附件关系。每封信最多带 8 个不同的结果 ID。临时助手只能向申请专家返回问题，不能在问题中转交附件。
- **收信**　运行时将回信绑定到收件角色的输入，确认收信后，该角色才能凭这封信读取原先私有的文件。只把编号写进正文不会授权。附件关系保存在数据库，重启和上下文压缩不会单独撤销授权。
- **转交**　ReAct 模式中，Leader 可以通过 `ask_expert` 转交已获授权的附件。Plan 模式中，`attachments` 引用已知 ID，`attachment_steps` 指定应转交哪些已完成的直接前置步骤的附件。只填 `depends_on` 时，后续专家收到前置步骤的结论文字。

## 模型、用户和核验程序分别看到什么

| 读取方 | 可见内容 |
| --- | --- |
| 当前 Agent | 有可读结果时，框架装配两个只读工具，并在模型输入中列出最近 12 份可见文件。模型按 ID 读取详情。启用工作空间后还可用 `list_files` 翻页查看目录 |
| 网页用户 | 执行日志可查看工具预览和回信。工作空间按当前会话 Leader 的权限列出可见的持久文件，下载的是经过掩码处理的文本。日志中出现专家的预览，不代表用户能下载专家的私有原件 |
| 交付核验程序 | 需要验证本次操作时，按执行项、回复、工具调用 ID 和工具名匹配原件，并检查字节数与摘要。分页结果、分析报告和专家自述都不能替代原始业务回执 |

预览、查询、下载和沙箱输入对常见凭据字段做掩码，无法识别所有敏感数据。小结果可能原样进入上下文，业务工具应在返回前移除无关敏感信息。

## 如何体验

默认的船厂样例很小。按[启动说明](getting-started.md)配置百炼密钥和测试库的 `TEAM_DATABASE_URL`，然后在同一个 PowerShell 窗口降低分流阈值。下方命令使用独立的 PostgreSQL schema，模型调用会计费。

```powershell
$env:TEAM_DATABASE_SCHEMA = "artifact_demo"
$env:TEAM_ARTIFACT_INLINE_BYTES = "256"
.\.venv\Scripts\python.exe main.py --port 8012
```

打开 [本地演示](http://127.0.0.1:8012/)，选 ReAct，依次发送两轮请求。

1. 请让物料管理员查询 WO-2401 的物料状态，通过回信附件把这次工具的完整结果快照交给 Leader。
2. 沿用上一轮附件，不重新查库存。筛选 shortage 大于 0 的物料，按缺口降序展示物料编码、缺口和单位。

打开「执行日志」查看快照预览、回信和后续读取调用。初始库存下应能查到 PLATE-08 缺少 8 块。模型可能采用不同的合理策略。可用[离线测试](../tests/features/test_workspace.py)稳定复现尾行读取、脱敏、原件核验和重启后的复用。

## 两个只读工具

查单条明细用 `read_result`，比较、排序和汇总用 `query_result`。只有跨文件关联、计算自定义指标等固定查询难以表达的任务，才需要启用 [Python 沙箱](sandbox.md)。下例展示 Agent 的调用参数，`result_id` 要替换为当前可见的真实编号。

### read_result

按物料编码检索船厂演示中的工单用料。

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

对开头的 10,001 张工单按延期天数降序取首行。即使只返回一条，排序仍覆盖整份工单数组。

```json
{
  "result_id": "res_0123456789abcdef0123456789abcdef",
  "fields": ["order", "days"],
  "order_by": "days",
  "descending": true,
  "limit": 1
}
```

结果的 `rows` 中只有 `{"order":"TAIL-MARKER","days":45}`，而 `matched` 为 10,001。如果只关心最大值，可以仅传结果 ID 和 `"metrics": [{"function":"max","field":"days"}]`，得到 `max_days = 45`。

工具对对象数组依次进行过滤、分组聚合、排序和分页。`matched` 表示聚合前的匹配数量，`total_rows` 是分页前的输出行数。重复键、非有限数等无法可靠解析的 JSON 只能按文本读取。

| 能力 | 限制 |
| --- | --- |
| 过滤 | `eq`、`ne`、`lt`、`lte`、`gt`、`gte`、`contains`，最多 16 项，同时满足 |
| 聚合 | `count`、`sum`、`avg`、`min`、`max`，最多 16 项。无字段的 count 统计行数 |
| 分页 | 默认 20，最多 100 行或 4,000 个字符。按约 6,000 字符的输出预算提前分页 |
| 选列 | `fields` 最多选择 32 个不同字段。只读工具不接受宿主机路径 |

## 存储与生命周期

[宿主配置](../app/settings.py)与[资源装配](../app/bootstrap/resources.py)支持以下环境变量。重启应用后生效。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `TEAM_ARTIFACT_DIR` | `.demo-data/postgres/<摘要>.artifacts/` | 未配置时驱动根据数据库地址、库名和 schema 划分目录。指定父目录后，宿主根据部署标识和 schema 创建子目录 |
| `TEAM_ARTIFACT_INLINE_BYTES` | 65536 | 默认 64 KiB。文本超过该值或 SDK 的单次工具结果上限时分流 |
| `TEAM_ARTIFACT_MAX_BYTES` | 16777216 | 单份原件最多 16 MiB，超过时明确报错 |
| `TEAM_ARTIFACT_TTL_SECONDS` | 604800 | 默认保留 7 天。等待审批等未结束任务仍受保护 |
| `TEAM_ARTIFACT_READ_LIMIT` | 32 | 同一根任务内各角色共用。读取、查询和 Python 分析均计次，扣减额度后执行失败也会计入 |

PostgreSQL 记录索引、归属、信件授权和用量，原件默认由[本地文件后端](../core/adapters/artifacts.py)保存。写入时先创建临时文件，再原子发布。登记索引前会再次核对执行权和配额。程序核验不占模型的读取次数。

运行时启动后清理一次，此后约每小时清理到期结果。普通快照默认保留 7 天，空间紧张时可提前回收。活动任务引用、收藏文件、正式交付、上传文件和内部审批凭据受保护。任务级临时文件在根任务结束后立即失去读取权。详见[四级可见范围与空间清理策略](workspaces.md)。

文件缺失、过期、损坏或无权限时读取会失败，历史日志中的预览可能仍然存在。查询最新数据可以重新调用业务工具。原件已清理时，复核当时的完整结果需要可用的历史备份。

原件默认按 UTF-8 明文保存在本机。请限制目录访问权限，将数据库和原件一起备份，不要将结果目录挂到静态站点。多个 worker 应访问同一持久文件目录。使用自定义父目录时，可将 `TEAM_NAMESPACE` 设为稳定且独立的部署标识。更换标识或 schema 前需迁移对应目录，否则数据库中的旧引用可能找不到原件。

如需替换原件存储，实现 [ArtifactBackend](../core/features/workspace/ports.py)，在[存储工厂](development.md#替换存储驱动)中用 `PostgreSQLStorage(dsn, schema=schema, artifact_backend=backend)` 注入。不同数据库和 schema 的后端命名空间应分开，以免互相清理文件。

目前面向纯文本与 JSON。超限混合媒体不作文本分析，工具应返回受控引用。数据源仍需先返回完整内容，每次统计也需要在工作线程中解析快照。大于存储上限的数据应优先在数据源分页或聚合。

## 开发入口

| 修改目标 | 对应代码 |
| --- | --- |
| 捕获工具原件、生成预览和动态工具目录 | [ArtifactMiddleware](../core/runtime/artifact_capture.py) |
| 控制可见范围、重放去重与过期清理 | [PostgreSQLArtifactStore](../core/adapters/postgres/workspace/store.py) |
| 输入校验和全量计算 | [ResultDocument](../core/features/workspace/query.py) |
| 读取与查询工具、掩码和配额 | [result_tools](../core/features/workspace/results.py) |
| 分工、回信、计划步骤和原始证据 | [信箱](../core/features/mailbox/tools.py)、[计划](../core/features/orchestration/models.py)、[核验](../core/features/mailbox/evidence.py) |

## 提交回执丢失

底层文件先写入，随后在事务中登记元数据、核验配额和租约。连接若在提交时断开，客户端无法判定是否已经提交。此时保留原件，相同调用重试时先校验已登记结果。后台清理只在一小时宽限期后复查没有元数据的候选，避免误删实际已发布的文件。
