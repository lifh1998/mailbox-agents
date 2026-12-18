# 会话交互契约

GET /api/sessions/{session_id} 和 SSE 快照增加 clarification，含 question、options、reply_id、tool_call_id、root_job_id。待答事件 clarification 对应同样的字段。pending 沿用原审批数据，增加 title、summary。

POST /api/sessions/{session_id}/answer 提交 reply_id、tool_call_id、kind、value，可附 request_id。成功及相同重试返回同一 202 回执。过期、跨会话或冲突返回 409，字段格式错误返回 422。审批继续使用 /decision。

当 `clarification.options` 含有 `{"id":"short","label":"10 分钟"}` 时，页面可提交以下 JSON。服务端从当前选项解析显示文本。

```json
{"reply_id":"reply-1","tool_call_id":"call-1","kind":"choice","value":"short","request_id":"request-1"}
```

每题都允许提交 `kind="text"`，此时 `value` 是用户输入的正文。当 options 为空数组时仅允许自由输入。提交后可能继续收到同一 reply_id 下不同 tool_call_id 的下一题，或收到独立的审批。审批请求仍仅接受用户对该回复的布尔决定，展示文案不会改变工具参数。
