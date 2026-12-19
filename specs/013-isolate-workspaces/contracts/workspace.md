# 接口
所有会话接口与订阅支持 user_id。未传沿用默认用户。Agent 通过结果标识读取文件，通过内置工具列举、生成和分析，不能传入宿主路径。新文件记录来源与执行身份。超限返回可判别错误。额度不足拒绝写入时不得扩大其他文件的授权。

- GET /api/sessions/{session_id}/workspace 使用 offset 和 limit 分页，返回用户总量、受保护字节、文件列表与 next_offset。
- GET /api/sessions/{session_id}/workspace/{result_id} 下载脱敏附件，未授权、过期、丢失与损坏统一返回 404。
- 角色使用 list_files、write_file、read_result、query_result 和可选 execute_python。share_file 与 pin_file 必须核对创建者和对应的人工批准。
- 沙箱只读取已授权的 inputs 文本，print 用于表达结论，emit 最多提交一份文本或 JSON。无可用后端时不开放工具。
- ArtifactQuotaExceeded 表示硬额度不足。工具以 quota_exceeded 指明原因。不能自动重放之前的业务写入。
