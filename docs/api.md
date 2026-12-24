# HTTP 接口与 SSE 订阅

[返回首页](../README.md) · [快速上手](getting-started.md) · [信箱与调度](architecture.md) · [审批与恢复](interactions.md)

启动应用后，可在 [FastAPI 文档](http://127.0.0.1:8000/docs)查看完整的请求和响应模型。实现见[路由](../app/api/routes.py)、[数据模型](../core/contracts/sessions.py)和[前端客户端](../web/app/main.js)。

## 用户与工作空间

演示模式下，对所有会话路径使用同一个 `?user_id=alice`，包括 SSE、审批、任务、历史和文件。POST 也可以在 JSON 正文中传入 `user_id`。冲突、重复或非法标识返回 422。未传时使用 `local-user`，兼容已有会话。用户 ID 长 1 到 64，允许字母、数字、下划线、连字符和点，首字符不能是点。此标识没有身份验证能力。

配置 [TEAM_AUTH_FILE](deployment.md#身份验证) 后，页面、会话和 SSE 使用同源 HTTP Basic。可省略用户 ID，若指定，必须与认证身份相同。无有效凭据返回 401，身份不符或跨站写入返回 403。`GET /api/identity` 返回 `authenticated` 和 `user_id`。运维探针 `/health/live` 与 `/health/ready` 免认证，不含业务数据。

- `GET /api/sessions/demo-1/workspace?user_id=alice&offset=0&limit=50` 返回当前 Leader 可见的文件、下一页偏移及用户总用量、受保护用量和额度。每页最多 100 项。
- `GET /api/sessions/demo-1/workspace/{result_id}?user_id=alice` 以附件形式返回经过常见凭据掩码的文本。无权、过期、缺失与损坏均返回 404。

四级可见范围和跨会话授权见[工作空间说明](workspaces.md)。下方最小示例沿用默认本地用户。

## 最小对话

在第一个终端按会话订阅。以下命令使用 Bash 和 curl，Windows PowerShell 可使用 `curl.exe`。浏览器客户端可直接使用 `EventSource`。

```bash
curl -N http://127.0.0.1:8000/api/sessions/team-001/stream
```

在第二个终端发送一条消息。

```bash
curl -i http://127.0.0.1:8000/api/sessions/team-001/messages \
  -H 'Content-Type: application/json' \
  -d '{"text":"查询 WO-2401 当前工序和备料情况","mode":"plan","request_id":"work-order-001"}'
```

HTTP 202 表示已受理。下面用短 ID 说明关联关系，调用后续接口时请替换为响应中的真实值。

```json
{
  "session_id": "team-001",
  "root_job_id": "R1",
  "job_id": "J1",
  "turn_id": "T1"
}
```

`root_job_id` 关联请求下的全部工作，`job_id` 定位具体工作项，`turn_id` 定位一次执行轮次。新请求使用新的 `request_id`。响应丢失时用相同标识和相同请求体重试。省略 `mode` 时使用 `react`，也可选 `plan` 或 `auto`。

## 接口一览

表中的相对路径都以 `/api/sessions/{session_id}` 开头。另有 `GET /api/team` 返回团队公开信息与示例。会话 ID 由客户端指定，长度 1 至 100，避免使用路径分隔符和角色键保留的 `::`。

| 方法 | 相对路径 | 用途 |
|---|---|---|
| GET | 空路径 | 最近的消息、任务、待审批和待澄清项。limit 默认 40，上限 100 |
| GET | `/messages?before=41&limit=40` | 向前读取早期消息。before 不含游标本身，返回页按正序排列 |
| POST | `/messages` | 提交新问题，正文长度 1 至 1500 |
| GET | `/stream` | 接收会话 SSE 事件，支持 `Last-Event-ID` |
| POST | `/answer` | 回答当前澄清问题 |
| POST | `/decision` | 审批具体的工具调用 |
| GET | `/jobs` | 列出会话任务 |
| GET | `/jobs/{job_id}` | 查看任务状态、模式和子项 |
| GET | `/jobs/{job_id}/events` | 用根任务 ID 查询历史日志，按 `after` 和 `limit` 分页 |
| POST | `/jobs/{job_id}/cancel` | 请求停止。仍在取消时返回 202，已结算时返回任务视图 |

遇到 409 时重新获取快照，检查会话是否忙碌、交互是否过期、请求 ID 是否被复用。找不到本会话中的任务时返回 404。请求体不符合模型时通常返回 422。

### 消息与最终答复

使用返回值 `next_before` 请求上一页，空值表示已经到头。`message_jobs` 随页携带关联的任务摘要。页序号只在当前会话内有意义，与执行事件序号和 SSE 游标相互独立。

快照中每条 `messages` 记录的 `root_job_id` 关联一次用户提问及其后续分工、专家回信和澄清问答。相同的问题也可能属于不同任务。旧消息缺少标识时保留原顺序。

`text` 保留原有消息内容。`answer_text` 只包含 Leader 消息中最后一次工具调用、工具结果或来信之后的可见正文。用户消息、专家回信和澄清问答的该字段为空。根任务状态为 `succeeded` 后，读取该任务最后一条助手消息的 `answer_text` 作为最终答复。单次 `done` 可能只代表一个专家执行结束。

### 计划授权和实际协助

会话快照或单个任务详情里的 `plan.steps[].assistance` 表示 Leader 为该步骤授予的只读范围，仅已授权的步骤带有此字段。例如 `{"enabled":true,"allowed_agents":["material"]}` 允许申请物料补查。执行时还要核对当前团队配置。

实际发起的请求列在根任务的 `assistance[]`。其中 `requester` 是申请方，`helper` 是协助方。`status="need_information"` 表示协助方已把问题返回给申请方，协助记录本身不含问题正文。只有快照里的 `clarification` 才表示用户需要提交 `/answer`。正式专家向 Leader 提问的回信也不创建用户输入卡片。

## 恢复交互

**澄清**　从会话的 `clarification` 读取标识后，向 `/answer` 提交以下格式。选项回答使用 `"kind": "choice"` 和选项的 `id`，自由输入则用 `"kind": "text"`。

```json
{
  "reply_id": "reply-1",
  "tool_call_id": "call-1",
  "kind": "text",
  "value": "WO-2401",
  "request_id": "answer-001"
}
```

**审批**　从会话的 `pending` 读取标识，核对 `plans` 中的操作预览后再向 `/decision` 提交。下面示例选择拒绝。不同的调用即使共用同一个 `reply_id`，也要分别使用对应的 `tool_call_id`。

```json
{
  "reply_id": "reply-2",
  "tool_call_id": "call-2",
  "approved": false,
  "request_id": "decision-001"
}
```

## 事件与重连

订阅按会话建立，可以在事件中用 `root_job_id`、`job_id` 和 `event_turn_id` 区分归属。判断最新状态时以 [SessionView](../core/contracts/sessions.py) 为准。

| 事件 | 客户端动作 |
|---|---|
| `snapshot` | 用最新快照重建界面 |
| `jobs_changed`、`turn_start` | 更新任务、会话状态和当前执行角色 |
| `activity`、`mail` | 显示工具进度、投递和收信摘要 |
| `trace_changed` | 对正在查看的根任务增量拉取执行日志，重复通知可合并 |
| `answer_delta`、`answer_segment` | 显示流式文本。内存总线会合并增量为可回放段，收到段时用它替换对应的临时增量 |
| `approval`、`clarification` | 展示确认卡或问题卡。用户操作前以当前卡片的 ID 为准 |
| `done` | 该工作轮次结束。检查快照的 `busy` 和目标根任务状态，再决定是否允许新问题 |
| `error` | 显示异常详情，按根任务查历史日志 |

运行中的普通状态事件可以省略 `messages`、`message_jobs` 和 `next_before`。缺字段时保留当前内容，不能将缺失解释为清空。初次订阅、恢复和任务终态会补齐最新窗口，客户端按消息序号合并相邻窗口。

浏览器原生 `EventSource` 在同一订阅自动重连时会带上最后的事件 ID。手动客户端按 SSE 的 `id` 字段记录游标，通过 `Last-Event-ID` 继续订阅。首次连接、事件窗口过期或内存总线已换实例时，服务端先给出快照。心跳使用 SSE 注释帧。历史日志分页使用独立的整数 `seq`，不要把它当作 SSE 游标。

```bash
curl http://127.0.0.1:8000/api/sessions/team-001
curl 'http://127.0.0.1:8000/api/sessions/team-001/jobs/R1/events?after=0&limit=100'
```

日志默认每页 100 条，最大 200 条。用上一页末条的 `seq` 作为 `after`，按序号去重，读到不足一页时停止。[日志面板](getting-started.md#查看执行日志)在收到通知或重连时补拉。窗口打开且任务未结束时，页面也会定期检查更新。日志保留可见输出，不逐字存储流式增量。

| [执行事件](../core/contracts/sessions.py)字段 | 用途 |
| --- | --- |
| `trace_id`、`job_id`、`turn_id`、`attempt` | 区分根任务、执行项、轮次与尝试次数 |
| `span_id`、`parent_span_id`、`links` | 配对同一次工具或模型调用的起止事件，定位父操作及合并收信等关联来源 |
| `timestamp`、`recorded_at`、`duration_ms` | 事件发生与入库的 Unix 时间（秒），以及记录到的耗时（毫秒） |
| `status`、`attributes` | 查看状态、模型用量、工具调用 ID 或收信数量等可选信息 |

同一次结构化判断中的后续纠正通过 `attributes.retry_of` 关联上一条尝试的 `span_id`。ReAct 的首步判断通过校验后，`attributes.action` 记录选定的动作。实际投递和工具结果各自有独立事件。

旧记录可能缺少这些字段。仅依据已有标识建立关联，避免按同名工具或相邻时间猜测。

### 连接与状态保护

- 页面打开另一会话期间暂停发送、回答、审批和停止操作。加载失败后还原旧会话 ID，保留未发送的草稿。
- 默认缓存最近 64 个会话的事件总线，正在执行或有订阅者的总线仍可继续使用。每个内存订阅最多排队 256 条事件，落后的订阅者单独接收新快照，其他订阅者继续跟播。
- Redis 驱动在回放追平后和空闲心跳时核对持久化视图。若终态发布失败，客户端可收到沿用旧游标的修正快照。不要按事件 ID 过滤 `snapshot`。Leader 正在输出正文时暂缓快照替换。
