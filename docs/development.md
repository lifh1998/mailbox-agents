# 开发与扩展

[返回首页](../README.md) · [信箱与调度](architecture.md) · [执行模式](execution.md) · [HTTP 与 SSE](api.md) · [测试与评估](testing.md)

如果只想接入自己的业务，先准备一份专家 Agent 角色说明、一个工具工厂和一份团队配置。开发者可以复用调度器、信箱、上下文管理和审批续接。

## 更换业务

在代码中，专家 Agent 通过 `MemberRegistration` 注册。HTTP 接口沿用 `members` 和 `role="member"`，角色的显示名称由业务方指定。

业务工具可以直接返回文本或 JSON。框架自动处理[大工具结果与附件](artifacts.md)。避免使用[信箱、查询和工作空间的内置工具名](../core/team/member.py)。自定义存储驱动需实现 [ArtifactStore](../core/ports/artifacts.py)，并将信件与附件授权纳入同一事务。

1. 默认 [Leader](../core/team/leader.py) 从 [AGENT.md](../core/team/AGENT.md) 读取通用协作指令。为每位专家 Agent 编写一份 [角色 Markdown](../shipyard/roles/)，文件头的 `description` 提供给 Leader，正文与内置专家提示词一同提供给该专家。
2. 用 [MemberRegistration](../core/team/member.py) 注册角色、工具工厂和审批配置。参考 [船厂装配](../shipyard/team.py) 用异步上下文管理器建立和释放 MCP 连接。使用只读标记时请确认服务端可信。默认专家任务不会自动重试。
3. 用 [TeamApp](../core/team/app.py) 集中组装固定专家、动态资源、审批预览和示例。调用 `api.create_app(team=...)` 提供网页和 HTTP 接口。旧的 `create_app(members=...)` 与 `create_team_service` 仍可用。
4. ReAct 模式下 Leader 用 `ask_expert` 分工，Plan 按计划自动投信。专家直接输出最终答复，运行时负责[交付和核验](interactions.md#回信和核验)。缺少必要信息时，专家通过 `ask_requester` 向本次请求方提问。只有 Leader 可调用 `ask_user` 向用户澄清。要允许专家互相补查，请设置[团队方向与计划授权](assistance.md#配置通信方向)。

### 专家身份与升级

内置 PostgreSQL 驱动按 schema 区分团队。将 `AgentRole.role_id` 作为稳定的身份标识，`name` 用作界面和模型看到的名称。首次登记时，[角色仓库](../core/adapters/postgres/mailbox/roles.py)保存固定邮箱地址与名称归属。之后只修改 `name` 即可，原邮箱里的状态、文件和未完成工作仍然有效。历史名称不能交给不同的角色 ID。

若目标 schema 已有只记录专家名称的历史分工，第一次启动应保留原团队配置，让框架先完成身份绑定。若此时需要改名，可以在注册时显式声明原名，例如 `AgentRole("material", "物料专员", path, legacy_name="物料管理员")`。绑定后可以移除 `legacy_name`。无法识别的活动分工、名称冲突或两个历史邮箱合并会阻止启动。请核对名册和历史数据，避免直接把旧名分配给新角色。

所有 worker 应同时更新名册并重启。自定义存储需要实现[身份绑定、名称与地址转换](../core/ports/storage.py)，并在读取专家任务时填充 `Job.identity`。内置工作空间的共享、收藏还需要驱动提供 `commit_approval`，使文件变更和回执能在同一事务提交。

### 最小接入示例

以文档可见范围为例，准备 `editor.md`，在文件头声明能力与可核验的字段。

```markdown
---
description: 查询当前文档的可见范围。核对指定目标时传 target.visibility。仅支持核对。
---
调用 inspect_setting 核实当前可见范围，用实际返回值回答。
```

```python
from pathlib import Path
from agentscope.tool import FunctionTool
from api import create_app
from core import AgentRole, Finding, MemberRegistration, Observation, Target, TeamApp


def inspect_setting() -> str:
    """读取示例文档的当前可见范围。"""
    return "private"


def verify(target: Target, read: Observation) -> Finding | None:
    if read.name == "inspect_setting" and target == {"visibility": read.output}:
        return Finding(status="no_change", result="当前可见范围已符合目标。")
    return None


editor = MemberRegistration(
    AgentRole("editor", "文档管理员", Path("editor.md")),
    tools=lambda store, job: (FunctionTool(inspect_setting, is_read_only=True),),
    verify=verify,
)
team = TeamApp(members=(editor,))
app = create_app(team=team)
```

### 在脚本中直接运行团队

沿用上面的 `team` 定义，脚本可以省略 `api` 导入和 `create_app` 调用。下面的函数等待任务完成或需要用户介入，返回会话快照和本轮执行记录。

```python
import asyncio
from contextlib import aclosing


async def inspect_document(team, store, model):
    async with team.open(store, model) as running:
        session_id = "docs"
        turn = await running.sessions.submit(session_id, "查询文档可见范围", mode="auto")
        async with aclosing(running.events.subscribe(session_id)) as events, asyncio.timeout(120):
            async for event in events:
                if event["type"] not in {"snapshot", "jobs_changed", "done", "approval", "clarification"}:
                    continue
                view = running.sessions.get(session_id)
                if view.pending or view.clarification or not view.busy:
                    return view, running.tasks.history(session_id, turn.root_job_id)
```

收到待处理卡片时，在同一团队中调用 `running.interactions.answer(session_id, answer)`、`approve(session_id, card.reply_id, tool_call_id=card.tool_call_id)` 或 `reject(session_id, card.reply_id, tool_call_id=card.tool_call_id)`，其中 `card = view.pending`。脚本退出后也可使用原存储重新打开团队，读取快照后恢复。旧的 `running.service` 入口仍可用。

`team.open` 退出时先停止调度器再释放动态专家资源。脚本自己传入的存储和模型由脚本关闭。需要 MCP 时参照 [船厂定义](../shipyard/team.py) 的 `TeamApp(load_members=...)`。部署网页时由 [open_application](../bootstrap/application.py) 负责整个生命周期。

## 目录与分层

对话请求先经过 `api → service → core/session`。会话层通过 [JobRuntime](../core/ports/session.py) 唤醒执行器，运行时按[团队配置](../core/team/execution.py)创建角色并执行。应用启动时，[open_application](../bootstrap/application.py) 将会话、任务、事件和文件读取入口交给对应的应用服务。脚本也可以直接使用 [TeamApp](../core/team/app.py)。

### 应用与业务

| 位置 | 修改入口 |
|---|---|
| [main.py](../main.py) 和 [bootstrap/](../bootstrap/) | 选择默认团队、读取[运行配置](../config.py)、装配模型与存储、启动和释放资源 |
| [api/](../api/) 和 [web/](../web/) | HTTP 路由、SSE 格式、错误状态码与页面交互 |
| [service/](../service/) | [聊天和团队资料](../service/chat_service.py)、[任务和执行记录](../service/task_service.py)、[按游标订阅与释放连接](../service/subscription_service.py)、[文件列表和下载](../service/workspace_service.py) |
| [shipyard/](../shipyard/) | 船厂专家、角色说明、业务工具、MCP 数据、操作核验和审批预览 |
| [tests/](../tests/) | [关键回归测试](testing.md)、脚本模型和临时数据库夹具 |

### 框架内核

| 位置 | 负责的工作 |
|---|---|
| [domain/](../core/domain/) | [任务状态](../core/domain/jobs.py)、[交互](../core/domain/interactions.py)、[分工进度](../core/domain/coordination.py)、[计划规则](../core/domain/plan.py)、[操作范围](../core/domain/operations.py)与[交付结果](../core/domain/outcomes.py) |
| [schemas.py](../core/schemas.py) 和 [ports/](../core/ports/) | 公开请求与响应模型，以及[会话](../core/ports/session.py)、[存储](../core/ports/storage.py)和[事件总线](../core/ports/bus.py)的接口 |
| [session/](../core/session/) | 请求受理、会话互斥、澄清与审批续接、查询、停止和事件回放 |
| [memory/](../core/memory/) | 绑定可信角色、记忆策略、检索排序、预算和审批预览，详见[记忆接入](memory.md) |
| [team/](../core/team/) | 团队定义、专家注册、能力检查与资源装配。原有 `core.TeamApp` 入口保留 |
| [orchestration/](../core/orchestration/) | [路由](../core/orchestration/mode.py)、[ReAct](../core/orchestration/react.py)、[Plan](../core/orchestration/plan.py)、[批量操作](../core/orchestration/batch.py)和[交付检查](../core/orchestration/delivery.py) |
| [mailbox/](../core/mailbox/) | 可独立测试的投递规则、信件模型和事务内的仓储契约。角色工具在 [agents/mailbox/](../core/agents/mailbox/) |
| [agents/](../core/agents/) | AgentScope [角色配置](../core/agents/configuration.py)、[状态转换](../core/agents/state.py)、[续接](../core/agents/continuation.py)、[上下文](../core/agents/context/)、[信箱](../core/agents/mailbox/)和[内置工具](../core/agents/tools/) |
| [runtime/](../core/runtime/) | [调度与租约](../core/runtime/dispatch.py)、[执行入口和异常收尾](../core/runtime/runner.py)、[单轮执行与暂停](../core/runtime/turn.py)、[进度和事件推送](../core/runtime/events.py) |
| [adapters/](../core/adapters/) | [通用写入保护](../core/adapters/base.py)、[日志采集](../core/adapters/history.py)、[PostgreSQL](../core/adapters/postgres/) 与[内存和 Redis 总线](../core/adapters/bus/) |

领域规则只接收数据。例如 [ExecutionContext.from_jobs](../core/domain/coordination.py) 由调用方传入当前任务和同组执行项。会话层通过接口调用运行时和存储，团队策略通过角色配置参与执行。具体实现由 [TeamApp](../core/team/app.py) 和[运行时装配](../core/runtime/assembly.py) 连接。[分层测试](../tests/test_architecture.py) 检查各层依赖方向。

[PostgreSQLStorage](../core/adapters/postgres/storage.py) 将同一连接交给任务、快照、计划、交互和信箱仓库。[JobAdmission](../core/adapters/postgres/execution/admission.py) 负责受理和去重，[JobLifecycle](../core/adapters/postgres/execution/lifecycle.py) 负责结算、取消和租约失效恢复。处理一次决定时，交互记录、任务重新入队和历史记录一起提交或回滚。

[数据库事务](../core/adapters/postgres/database.py)为同一 schema 内的写操作获取事务级咨询锁。这样可以让多个 worker 共用一套读后写规则，代价是同一团队的写事务会排队。独立读快照使用 `REPEATABLE READ, READ ONLY`。模型推理、远程工具和文件读写应在短事务之外完成。

## 替换存储驱动

默认宿主从 `TEAM_DATABASE_URL` 读取 PostgreSQL 连接信息，按 `TEAM_DATABASE_SCHEMA` 选择 schema，默认值为 `mailbox`。[连接初始化](../core/adapters/postgres/database.py)会创建缺失的 schema 和表。推荐预先为应用准备独立的 schema，令应用账号具备相应表的创建与升级权限。旧版 `TEAM_DB` 文件路径不再生效。框架保留原有 SQLite 文件，不会读取、删除或自动导入其中的历史记录。

使用 FastAPI 时，向 `create_app` 传入无参 `storage_factory`。每次进入应用生命周期，[宿主](../bootstrap/resources.py)创建一个新的存储实例，并在团队停止或启动失败时调用它的 `close()`。传入工厂后，宿主跳过默认 PostgreSQL 驱动的构造。下面沿用前文的 `team`，展示如何在工厂内部选择驱动。

```python
from api import create_app
from config import RuntimeSettings
from core.adapters.postgres import PostgreSQLStorage
from core.ports.storage import Storage

settings = RuntimeSettings.from_env()


def make_storage() -> Storage:
    return PostgreSQLStorage(settings.database_url, schema=settings.database_schema)


app = create_app(team=team, settings=settings, storage_factory=make_storage)
```

更换数据库时，让工厂创建自己的 [Storage](../core/ports/storage.py) 实现，驱动自行读取其连接参数并装配文件后端与配额。若使用 Redis 总线，请设置独立且稳定的 `TEAM_NAMESPACE`，同一团队的 worker 保持一致，避免总线按默认 PostgreSQL 连接信息推断命名空间。直接运行脚本时，将工厂创建的实例传入 `team.open(store, model)`，由脚本自行关闭。

| 职责 | 新驱动需保持的语义 |
| --- | --- |
| [受理与查询](../core/ports/session.py) | 同会话活动根互斥、重复请求复用回执、一致快照。可实现 `SessionWindowReader` 控制长会话读取量 |
| [工作与协助](../core/ports/storage.py) | 条件领取、租约校验、过期持有者失效。实现 `assistance_policy(job, policy)`，按持久化的原分工、计划步骤和当前团队策略限制授权。协助结论或追问与原申请方重新入队一起提交，内部追问不进入人机交互表 |
| 信箱与审批 | 投信、收件工作和附件关系原子提交。保存回信投递时间 `reported_at`，领取与读信共用[收信策略](../core/domain/mailbox.py)。收信检查点与已读标记原子提交。用 `commit_approval` 核对原始调用并保存本地变更回执 |
| [执行追踪](../core/ports/storage.py) | 实现 `record_trace(job, kind, content, **options)`，校验执行权或对应的等待状态，按根任务与事件键去重。历史查询支持按 `seq` 增量读取，复用[公开字段和脱敏规则](../core/adapters/history.py) |
| [文件](../core/ports/artifacts.py)与[记忆](../core/ports/memory.py) | 先验证归属与范围，再读取数据。文件回收不得影响活动引用。启用记忆后需支持后台领取、手动优先和遗忘保护。启用语义检索时还需要 [MemoryIndexQueue](../core/ports/memory_index.py) 与记忆写入同事务登记 |

适配新驱动后，可参考[测试工厂](../tests/support/postgres.py)为用例提供隔离环境，运行[多连接竞争](../tests/test_mailbox.py)、[中断恢复](../tests/test_interactions.py)和[计划授权](../tests/test_plan_assistance.py)回归。依赖 PostgreSQL SQL 语法的故障注入与造数步骤需要按新驱动调整。

### 驱动边界

框架只在团队装配时解析[记忆能力](../core/memory/resources.py)。各模块按需依赖 `TraceWriter`、`MessagePageReader`、`PagedDispatch` 等小接口。脚本可继续通过 `from core.adapters.postgres import PostgreSQLStorage` 打开存储。原内部路径 `core.team.strategies` 移至 `core.orchestration`，提取和冲突模型位于 [agents/memory/](../core/agents/memory/)。

| PostgreSQL 子模块 | 职责 |
| --- | --- |
| [database.py](../core/adapters/postgres/database.py) 与 [migrations/](../core/adapters/postgres/migrations/) | 连接池、事务、锁顺序、连接检活和有版本的建表脚本 |
| [execution/](../core/adapters/postgres/execution/) | 受理、工作项、租约、交互、状态、消息分页与执行日志 |
| [mailbox/](../core/adapters/postgres/mailbox/) | 角色地址、信箱、事务投递记录、协助和计划 |
| [memory/](../core/adapters/postgres/memory/) | 长期记忆、提取与索引队列、历史片段、访问记录 |
| [workspace/](../core/adapters/postgres/workspace/) | 原件元数据、授权、配额及过期回收 |

[工作单元入口](../core/ports/work.py)让驱动将一个完整同步操作交给工作线程。事务、读写和保存点共享该线程借出的连接。新驱动应保持单次提交内的操作在同一线程和连接完成，禁止将一个事务拆成多个独立的异步调度。调用模型、等待用户或推送事件前要退出事务。已有的同步脚本仍可使用 `transaction()`。

### 内部导入迁移

对外接入建议使用 `from core import TeamApp, MemberRegistration, Operation`。内置驱动可从 `core.adapters.postgres` 导入 `PostgreSQLStorage`。直接引用内部实现的脚本可按下表调整。

| 原模块 | 现位置 |
|---|---|
| `core.runtime.jobs`、`core.runtime.interactions`、`core.planning.domain` | `core.domain.jobs`、`core.domain.interactions`、`core.domain.plan` |
| `core.runtime.ports`、`core.runtime.storage` | `core.ports.session`、`core.ports.storage` |
| `core.orchestration.runner` | `core.runtime.runner.AgentRunner` 和 `core.agents.configuration.AgentConfiguration` |
| `core.team.routing`、`core.planning.routing` | `core.orchestration.react`、`core.orchestration.plan` 和 `core.orchestration.mode` |
| `core.context`、`core.mailbox`、`core.tools` | `core.agents.context`、`core.agents.mailbox`、`core.agents.tools`。分工状态在 `core.domain.coordination` |

## 替换实现

- 自定义 [Agent 工厂](../core/runtime/engine.py) 使用 `configure_agent(job, bus) -> AgentConfiguration`。从旧版迁移时移除第三个参数 `wake`。调度通知由会话层和运行时管理，`bus` 仍用于发布进度。
- 自行装配正式专家时，参考 [MemberRegistration.configure](../core/team/member.py)。创建 [MemberMailbox](../core/agents/mailbox/tools.py)，用 `mailbox.tools()` 注册追问工具，把同一对象传入 `AgentConfiguration(mailbox=mailbox, ...)`。更新角色提示词，引导模型输出结论，不要把运行时方法 `report_to_requester` 注册为模型工具。
- [AgentScopeSessionManager](../core/runtime/assembly.py) 为自定义 Agent 工厂装配默认执行器、快照读取器、查询和事件对象。替换执行器时实现 [JobRuntime](../core/ports/session.py) 并直接构造 [SessionManager](../core/session/manager.py)。可执行示例见 [交互测试](../tests/test_interactions.py)。
- [冲突范围](../core/ports/memory_conflicts.py)由驱动提供版本摘要并在同一写事务内复核。旧驱动可显式关闭 `detect_conflicts`。历史检索启用时需要提供 [HistoryStore](../core/ports/memory_history.py) 和成功任务投影，访问排序通过[可选统计接口](../core/ports/memory_usage.py)接入。
- [存储协议](../core/ports/storage.py) 将查询、受理、调度和投信分开。新增存储可复用 [BaseJobStorage](../core/adapters/base.py) 的租约和取消检查。驱动需提供能保护读后写的事务、检查点和结算方法，并实现所使用的存储协议。
- 新增总线可继承 [ConversationBus](../core/ports/bus.py)，实现 `_publish` 和 `_read`。基类统一事件标识、快照、心跳和订阅清理，驱动处理消息保存和游标。通过 `team.open(..., bus_factory=...)` 注入。
- 原有 `from service import TeamApp, ConversationService, create_team_service` 继续可用。`ConversationService` 指向 `core.AgentScopeSessionManager`。直接导入旧内部模块 `service.team` 和 `service.service` 的脚本请改用 `core` 的公开入口。模型配置和凭据分别在 [bootstrap/model.py](../bootstrap/model.py) 和 [bootstrap/credentials.py](../bootstrap/credentials.py)。
