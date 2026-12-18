# Feature Specification: 通用 Team 框架

## User Scenarios & Testing

### User Story 1 - 注册团队成员 (Priority: P1)

集成者为专家 Agent 提供 Markdown、模型和工具，Team 提供唯一的 Leader。Leader 读取通用协作指南以及当前成员的描述。

### User Story 2 - 协作、澄清和审批 (Priority: P1)

成员收到分工后可以交付成果，也可以说明信息缺口，将任务交回 Leader。Leader 可以补足信息、向用户澄清、向原成员发续件。成员的业务工具可以独立发起审批，用户的决定恢复该成员。

### User Story 3 - 从中立入口启动 (Priority: P2)

默认应用可在未注册业务成员和业务工具时启动。现有学习数据留在原数据库，默认服务使用独立的数据文件。

### Edge Cases

成员 Markdown 缺描述或提示正文时报告明确配置错误。等待澄清或审批时，用户可以刷新或停止任务。用户重复提交决定时只受理一次。成员发回补充请求后，Leader 无需等待不存在的子任务。

## Requirements

### Functional Requirements

- FR-01 框架提供一个固定 Leader，默认提示与通用 AGENT.md 不含应用业务规则。成员名册只向 Leader 提供名称及能力描述。
- FR-02 成员 Markdown 声明 description 和角色提示正文。框架提供成员通用提示与信箱工具。
- FR-03 内置工具与业务工具分别装配。Leader 用内置工具协调，业务审批由持有业务工具的成员发起。
- FR-04 以实际工具动作、回信和持久状态推进流程。移除依赖特定问法、匹配回复措辞或自动补发业务工具调用的兜底。
- FR-05 默认界面与启动服务不装配学习业务。保留既有学习会话、审批和已保存数据的原始数据库。
- FR-06 框架目录可供其他团队复用，应用负责装配和展示。

### Key Entities

团队、成员配置、分工、回信、审批、澄清、待恢复任务。

## Success Criteria

### Measurable Outcomes

- SC-01 在默认配置中检查 Leader 的工具，只有内置协作能力。换用不同成员 Markdown 后无需修改 Leader。
- SC-02 同一根任务内，成员请求信息、Leader 续派、成员交付全程通过信箱。批准仅执行一次写入，拒绝执行零次。
- SC-03 默认界面可加载且无学习业务入口。旧学习数据未移动或删除。

## Assumptions

Leader 代表团队直接与用户交互。成员可要求 Leader 补充信息，也可发起业务工具审批。成员发出补充请求后结算本次分工执行，续件接受新的分工编号。默认没有业务成员，测试用角色作为集成示例。
