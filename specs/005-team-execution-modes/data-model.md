# 数据模型

- jobs 的根记录包含 requested_mode 与 mode。无字段时按 react 读取。message.request_id 在会话内幂等。answer、decision、inbox、summary 一律复用根标识。
- execution_plans 按 root_job_id 保存当前版本和阶段、步骤、前置依赖、成员、指令、是否评估、投递轮数和回执。新版本保留已执行分工。信箱幂等键包含步骤和轮次。成员提问在 Leader 的评估阶段处理。
- execution_events 保存单调序号、时间、任务、角色、事件类型、公开内容和去重键。仅允许按所属会话的根任务读取。
- 根任务依次经历排队、运行、可多次挂起与恢复、成功或异常终态。取消请求排空执行中成员后才释放会话。中断后租约失效的旧执行者不能提交。
