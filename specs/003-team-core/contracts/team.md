# Team 接入契约

业务成员提供 Markdown 角色文件、工具和可选模型配置。Markdown 以 YAML 元数据声明 description，正文为角色提示词。框架自动加上协作提示与回信工具。

Leader 提供 ask_expert 与 ask_user。成员使用 report_to_leader 交付，或使用 ask_leader 带问题与进度结束本次分工。后续分工沿用根任务并使用新编号。审批由实际工具申请触发，继续使用原 HTTP 决定与澄清接口。

GET /api/team 提供当前入口名称和成员名册。空团队只有内置 Leader，无需业务服务即可启动。默认数据库使用 .demo-data/team.sqlite3。
