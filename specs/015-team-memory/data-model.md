# 记忆模型与并发不变量

- MemoryDraft 提供 role_id、key、content、category、importance、expires_at。稳定主题按 Unicode 规范化、空白折叠及大小写归一。类别为 preference、fact、episode 或 temporary。
- MemoryEntry 在草稿上增加 memory_id、user_id、created_at、updated_at、source_root_id、version、explicit。定位使用不透明编号。更新同主题沿用编号并推进版本，自动候选不得覆盖显式值。若更新会与其他主题的正文冲突，保留现有两项并拒绝隐式合并。
- 所有权按 user_id + role_id 分区。空角色代表用户共享，leader 代表协调者私有。读取为共享及当前角色的并集。专家只能写本角色。历史名和会话字符串不能代替角色 ID。
- 遗忘后删除有效内容，以摘要阻止同主题或同内容的自动恢复。按请求事件的递增序号拦截已在途的旧提取。需要重新记忆时用户通过新一次明确审批恢复。
- MemoryTicket 提供 root_id、token、attempts。一个成功根任务只登记一次。队列状态包括等待、持有租约、成功和耗尽重试。租约 120 秒，最多尝试三次。领取令牌失效的旧消费者不得写入。

## 持久化约束与状态迁移

| 对象 | 约束 | 失败与退出 |
| --- | --- | --- |
| memories | 主键 memory_id，归属内主题和内容摘要分别唯一。更新写回来源根任务与请求事件序号 | 超过有效期即不可查询，后台旧版本无法覆盖更新的条目 |
| memory_forgetting | 保留归属、主题摘要、内容摘要和删除时的事件序号，不存原始正文 | 同一用户删除前已受理的自动提取整批跳过。后续新任务仍按归属核对摘要 |
| memory_extractions | 每个根任务最多一行。保存用户、请求序号、尝试次数、可领取时间、令牌和失败类别 | 正常停机释放租约并归还一次尝试。失联后用截止时间和令牌阻止旧执行者提交 |
| interactions | 复用本地批准标记和简短操作回执 | 记忆、交互提交标记和工具结果在同一事务中更新，进程恢复后补回执 |

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> leased: 领取并记录新令牌
    leased --> done: 提取完成并原子提交
    leased --> queued: 正常停机或可重试异常
    leased --> leased: 旧租约超时且仍可接管
    leased --> failed: 尝试次数耗尽
```

时间使用 Unix 秒存储，查询结果转换为 UTC。自动提取的请求顺序取原始请求事件的序号，不能用模型完成时间。有效期从写入候选时计算。只有手动批准的新增或修订可以覆盖已确认的主题。
