# 内核与工具契约

- core.domain.memory 提供 Memory、MemoryDraft、MemoryEntry、MemoryTicket、MemoryValidationError。core.memory 提供 MemoryService、MemorySession 和敏感信息筛选。
- MemoryStore 按范围提供 candidates、find、current，按已领取的任务提供 put 和 forget。后台接口为 configure_extraction、claim、complete、fail、release。候选不接受模型声明的 user_id。
- remember(content, category, scope, key, importance) 与 forget(memory_id) 需要逐次批准，预览内容变化后旧授权失效。失败不能伪装成成功。工具只返回受控摘要和必要元数据。
- recall(query, category, limit) 与 list_memories(offset, limit) 只读。查询 1 至 500 字符，主题 1 至 80 字符，单页或单次工具检索最多 20 条。scope 只接受 user 和 agent。私有记忆不通过信箱自动扩散。
- MemoryService.bind(job, role_id) 生成绑定执行主体的会话。background(query, count_tokens) 接受调用方的异步计数函数，连同背景标记一起限制令牌数。默认最多 5 条、1500 令牌，失败安全省略。
- Worker.start()、shutdown() 与 run_once() 分别负责启动、关闭及处理一条工作。提取超时短于租约，取消归还工作，失败只记录类别。

## 运行参数与权限

| 调用 | 默认参数 | 范围与输出 |
| --- | --- | --- |
| remember | category=preference，scope=agent，importance=0.8，key 省略时由正文摘要派生 | 同步保存后仅返编号、版本、范围、类别与到期时间。修改相同主题应沿用原 key |
| forget | memory_id 必填 | 复核持有人、预览版本和当前审批，成功时只返回编号和 forgotten 标志 |
| recall | category 省略，limit 取 top_k | 只检索最近 500 条可见记录。无命中返回空列表。检索不消费文件读取额度 |
| list_memories | offset=0，limit=10 | 按最近更新顺序分页，支持翻阅检索窗口以外的旧条目 |

这四个名称由团队保留。ReAct 的 Leader 可管理用户共享和 Leader 私有条目。Plan 的 Leader 只能读取。专家可以查询本用户的共享记录，并管理自己角色名下的条目。记忆工具调用不作为业务交付凭据，管理操作不新增外部业务授权。

## 一致性边界

- 记忆工具由宿主取得真实的角色、回复和调用编号。发起工具调用时保存预览，审批恢复后在 LocalApprovalStore.commit_approval 内重新计算。预览不一致时回滚，重新申请需要新的调用。
- 后台工作从持久根任务确认用户和请求时间，仅对实际投递且得到确认的专家建立私有事件。持有者只能用本次领取令牌交付，超时、重复交付和旧轮次均不能写入。
- 自动召回不修改 AgentState。主动工具返回会走正常的 SDK 对话与审批快照。遗忘不会清除这些历史材料。宿主环境变量、脚本配置和使用示例见[使用文档](../../../docs/memory.md)。
