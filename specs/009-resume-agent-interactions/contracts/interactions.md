# 交互约定

审批卡片与 POST /api/sessions/{session_id}/decision 请求携带 reply_id、tool_call_id。决定还携带 approved 和可选 request_id。旧客户端仅第一张无歧义审批卡可省略调用 ID。重复请求按原内容重放，决定冲突、调用过期或不明确时返回 409。问题回答沿用问题的调用标识。受理返回原 job_id 与独立 turn_id。SSE 和页面逐项核对调用身份。

单目标 target 继续可用。一次委派可显式传入同成员的独立目标列表 targets，最多 12 项。可自动合并同一支持成员、同类且独立的初始单目标分工。存在依赖、review_required 或 separate_delivery 时不自动合并。每次只批准一个调用，成员按实际结果一次汇报。
