# 实体

- AgentRole.role_id 与 AgentRole.name 在团队内分别唯一，内置 leader 标识保留。AgentRole.prompt_path 指向 Markdown。MemberProfile.description 为非空字符串，MemberProfile.prompt 为非空正文。
- Team.leader 为内置角色。Team.members 为注册的角色配置。
- Job.root_job_id 串联分工、请求补充、续件和用户决定。Job.actor_session_key 定位发起方。分工的回信与补充请求共用一次投递凭据。
- PendingApproval.reply_id 定位待回复审批，决定任务回到原 Actor。PendingQuestion 继续用回复与工具调用 ID 定位。
