# HTTP 契约

- GET /api/team 提供 modes。POST /api/sessions/{id}/messages 接受 text、request_id 和可选 mode（react 默认、plan、auto）。受理或相同请求重试返回 202，重复键不同内容或会话忙返回 409，非法模式返回 422。
- 会话和任务视图增补 requested_mode、mode 和 plan。busy 在非终态为真。answer、decision 和 cancel 沿用原协议。
- GET /api/sessions/{id}/jobs 列出历史根任务。GET /api/sessions/{id}/jobs/{root}/events 支持 after 游标。无权属或非根标识返回 404。旧任务可无事件。

## 示例

提交到 `POST /api/sessions/team-001/messages`。相同请求重试时保持三个字段不变。

```json
{"text":"核查工单 WO-2401 的进度及物料缺口","request_id":"check-01","mode":"plan"}
```

响应的 `root_job_id` 用于查询本轮任务和事件。审批、回答继续使用原交互标识，不接收新的模式选择。自动模式在选择完成前 mode 为 auto，选择后 requested_mode 仍为 auto，mode 更新为 react 或 plan。

日志按 seq 升序返回，after 默认 0，limit 范围 1 至 200，默认 100。下一页传入上页最后一条的 seq。事件包含 job_id、timestamp（Unix 秒）、actor、可空的 step_id、kind、name 与 content。任务清单省略计划详情，任务单项和会话快照提供步骤进度。
