# HTTP 与 SSE 契约草案

## 受理与查询

| 路由 | 约定 |
|---|---|
| `POST /api/sessions/{session_id}/messages` | 保留 `text`，可附加客户端生成的 `request_id`。持久化后返回 `202`、`session_id`、首个执行项的 `job_id`、`root_job_id` 及兼容用的首轮 `turn_id` |
| `POST /api/sessions/{session_id}/decision` | 保留 `reply_id` 与 `approved`，可附加 `request_id`。批准决定关联原组及原回复。重复同一决定返回原回执，反向决定或过期回复返回 `409` |
| `GET /api/sessions/{session_id}` | 保留消息、`pending`、`active`、`busy` 和 `working`。增加当前及最近的根任务摘要。`active` 继续表示协调员的执行状态，根任务状态用于整组进展和停止操作 |
| `GET /api/sessions/{session_id}/jobs/{job_id}` | 返回单项状态、尝试次数及可显示的结果。查询根任务时附未完成执行项摘要。跨会话或未知 ID 返回 `404` |

同一会话以相同 `request_id` 与内容重发时获取原回执，相同标识与不同内容返回 `409`。旧请求可以省略客户端标识，服务仍为每次受理分配任务 ID。审批等待状态以仍有效的快照和持久决定一并判断。

## 取消

`POST /api/sessions/{session_id}/jobs/{job_id}/cancel` 接受逻辑任务 ID。根任务影响组内未完成的工作，普通执行项只影响该项。调度器按执行项 ID 定位正在运行的协程。

- 已接受且仍在收尾时返回 `202` 和当前状态。重复请求得到当前状态。
- 已达到终态时返回 `200` 和原状态。未知或会话归属不匹配返回 `404`。
- `waiting_approval` 中取消时关闭原审批断点。后续旧决定由服务端拒绝。
- 根组取消持久化后，排队项不得启动。已运行项收尾后根任务进入 `cancelled`。与取消竞争的本地业务写入按事务先后确定结果，已经提交的结果保留。

## SSE

`GET /api/sessions/{session_id}/stream` 继续服务当前会话。内存总线使用实例代数和序号，Redis 总线使用共享 Stream 游标。客户端把游标作为不透明标识。首次连接或游标失效时通过 `snapshot` 提供基线，窗口内游标回放其后的事件。原生 EventSource 断线触发重连，带业务数据的错误事件按任务处理。

`turn_start`、`done`、`error` 继续描述执行轮次，增加 `job_id` 和 `root_job_id` 归属。受理和取消可通过 `jobs_changed` 更新任务控件。SSE 会话快照与 HTTP 查询的任务状态一致。增量文本与左栏活动保持实时，任务页以持久状态决定审批按钮和取消按钮。

`approval` 在待审批状态提交后发布，并携带 `reply_id` 和业务视图的 `pending` 字段内容。学习助手继续在事件顶层提供 `plans`，前端也可以通过会话快照读取同一份待审批数据。
