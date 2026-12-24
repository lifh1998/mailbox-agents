# 开发与扩展

[返回首页](../README.md) · [信箱与调度](architecture.md) · [执行模式](execution.md) · [HTTP 与 SSE](api.md) · [测试与评估](testing.md)

如果只想接入自己的业务，先准备一份专家 Agent 角色说明、一个工具工厂和一份团队配置。开发者可以复用调度器、信箱、上下文管理和审批续接。

## 更换业务

在代码中，专家 Agent 通过 `MemberRegistration` 注册。HTTP 接口沿用 `members` 和 `role="member"`，角色的显示名称由业务方指定。

业务工具可以直接返回文本或 JSON。框架自动处理[大工具结果与附件](artifacts.md)。避免使用[信箱、查询和工作空间的内置工具名](../core/team/member.py)。自定义存储驱动需实现 [ArtifactStore](../core/features/workspace/ports.py)，并将信件与附件授权纳入同一事务。

1. 默认 [Leader](../core/team/leader.py) 从 [AGENT.md](../core/team/AGENT.md) 读取通用协作指令。为每位专家 Agent 编写一份 [角色 Markdown](../shipyard/roles/)，文件头的 `description` 提供给 Leader，正文与内置专家提示词一同提供给该专家。
2. 用 [MemberRegistration](../core/team/member.py) 注册角色、工具工厂和审批配置。参考 [船厂装配](../shipyard/team.py) 用异步上下文管理器建立和释放 MCP 连接。使用只读标记时请确认服务端可信。默认专家任务不会自动重试。
3. 用 [TeamApp](../core/team/app.py) 集中组装固定专家、动态资源、审批预览和示例。调用 `api.create_app(team=...)` 提供网页和 HTTP 接口。旧的 `create_app(members=...)` 与 `create_team_service` 仍可用。
4. ReAct 模式下 Leader 用 `ask_expert` 分工，Plan 按计划自动投信。专家直接输出最终答复，运行时负责[交付和核验](interactions.md#回信和核验)。缺少必要信息时，专家通过 `ask_requester` 向本次请求方提问。只有 Leader 可调用 `ask_user` 向用户澄清。要允许专家互相补查，请设置[团队方向与计划授权](assistance.md#配置通信方向)。

### 专家身份与升级

内置 PostgreSQL 驱动按 schema 区分团队。将 `AgentRole.role_id` 作为稳定的身份标识，`name` 用作界面和模型看到的名称。首次登记时，[角色仓库](../core/adapters/postgres/mailbox/roles.py)保存固定邮箱地址与名称归属。之后只修改 `name` 即可，原邮箱里的状态、文件和未完成工作仍然有效。历史名称不能交给不同的角色 ID。

若目标 schema 已有只记录专家名称的历史分工，第一次启动应保留原团队配置，让框架先完成身份绑定。若此时需要改名，可以在注册时显式声明原名，例如 `AgentRole("material", "物料专员", path, legacy_name="物料管理员")`。绑定后可以移除 `legacy_name`。无法识别的活动分工、名称冲突或两个历史邮箱合并会阻止启动。请核对名册和历史数据，避免直接把旧名分配给新角色。

所有 worker 应同时更新名册并重启。自定义存储需要实现[身份绑定、名称与地址转换](../core/runtime/storage.py)，并在读取专家任务时填充 `Job.identity`。内置工作空间的共享、收藏还需要驱动提供 `commit_approval`，使文件变更和回执能在同一事务提交。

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
from app import create_app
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

`team.open` 退出时先停止调度器再释放动态专家资源。脚本自己传入的存储和模型由脚本关闭。需要 MCP 时参照 [船厂定义](../shipyard/team.py) 的 `TeamApp(load_members=...)`。部署网页时由 [open_application](../app/bootstrap/application.py) 负责整个生命周期。

## 目录与分层

项目有三个 Python 入口。业务接入用 `from core import TeamApp`，HTTP 组装用 `from app import create_app`，船厂实例由 [main.py](../main.py) 选择。只导入应用服务不会创建 FastAPI 实例、打开数据库连接或加载 AgentScope。

```mermaid
flowchart TD
    M["main.py"] --> F["app/factory.py"]
    M --> S["shipyard · 业务定义"]
    S --> T["core/team · 团队装配"]
    F --> B["app/bootstrap · 实例生命周期"]
    F --> H["app/api · HTTP 与 SSE"]
    B --> A["app/service · 应用用例"]
    H --> A
    A --> C["core/features/session · 会话"]
    B --> T
    B --> D["core/adapters · 存储与外部服务"]
    T --> R["core/runtime · 调度与执行"]
    R --> P["core/features · 功能规则和工具"]
    R --> K["core/sdk · 模型和消息"]
    C --> I["core/contracts · 共享契约"]
    P --> I
    K --> I
    D --> I
```

箭头表示主要代码依赖。运行时通过注入的端口调用具体驱动。团队装配可选择默认内存总线，独立创建 PostgreSQL 驱动时才延迟装配默认检查点编解码器。

### 修改一个功能从哪里开始

| 目标 | 主要入口 | 需要一起核对的边界 |
|---|---|---|
| 新增 HTTP 用例 | [路由](../app/api/routes.py) → [应用服务](../app/service/) | [请求与视图](../core/contracts/sessions.py)，[身份绑定](../app/api/deps.py) |
| 修改用户问题的受理与实时订阅 | [会话](../core/features/session/) | [会话端口](../core/features/session/ports.py)、[总线契约](../core/contracts/bus.py) |
| 新增专家或替换业务 | [业务团队](../shipyard/team.py)、[角色描述](../shipyard/roles/) | [专家注册](../core/team/member.py)，[Leader 说明](../core/team/AGENT.md) |
| 修改投信、回信或防重复逻辑 | [信箱](../core/features/mailbox/) | [投递规则](../core/features/mailbox/delivery.py)、[收件与确认](../core/features/mailbox/middleware.py)、[数据库实现](../core/adapters/postgres/mailbox/) |
| 调整 ReAct、Plan 和模式选择 | [编排](../core/features/orchestration/) | [计划状态](../core/features/orchestration/models.py)、[协助](../core/features/assistance/) |
| 修改记忆 | [记忆装配](../core/features/memory/module.py) → [服务](../core/features/memory/service.py) | 同目录的 [端口](../core/features/memory/ports.py)、[无状态 Agent](../core/features/memory/agents/)、[后台任务](../core/features/memory/workers/) |
| 改变上下文、审批或澄清 | [上下文](../core/features/context/)、[交互](../core/features/interaction/) | [执行轮次](../core/runtime/turn.py)，[检查点](../core/sdk/checkpoints.py) |
| 扩展文件、工具结果和沙箱 | [工作空间](../core/features/workspace/) | [文件端口](../core/features/workspace/ports.py)、[沙箱端口](../core/features/workspace/sandbox.py) |
| 修改执行与重启恢复 | [调度器](../core/runtime/dispatch.py)、[执行器](../core/runtime/runner.py) | [数据库租约](../core/adapters/postgres/execution/jobs.py)、[恢复](../core/adapters/postgres/execution/lifecycle.py) |
| 修改浏览器 | [页面装配](../web/app/main.js)、[会话网络](../web/session/) | [对话](../web/chat/)、[任务](../web/jobs/)、[日志](../web/trace/)、[工作空间](../web/workspace/) |

### 模块依赖规则

- [contracts](../core/contracts/) 只放跨能力共享的数据和协议。单个功能所需的模型、规则和端口由该功能自己维护。功能间允许单向引用，由[依赖测试](../tests/test_architecture.py)检测循环。
- [sdk](../core/sdk/) 负责 AgentScope 消息、状态、模型调用和本地工具调用标识。能力内的 SDK 工具负责参数转换与授权，纯模型和端口不能导入 SDK。
- [runtime](../core/runtime/) 控制执行项调度、租约和生命周期。[团队定义](../core/team/app.py)装配需要的功能。后台功能实现启动、清理与关闭方法，调度器无需知道记忆如何提取。
- [adapters](../core/adapters/) 提供外部服务与存储实现。PostgreSQL 仓库通过 [Checkpoints](../core/contracts/checkpoints.py) 处理不透明的执行状态与信件。旧库仍保留原 JSON 格式；传入 `checkpoints=` 可采用自定义编解码器。
- [app/bootstrap](../app/bootstrap/) 管理配置与资源生命周期。应用服务只使用面向用例的接口，框架内部禁止引用 `app` 或 `shipyard`。业务入口不负责初始化连接、挂载页面或创建 API。

## 替换存储驱动

默认宿主从 `TEAM_DATABASE_URL` 读取 PostgreSQL 连接信息，按 `TEAM_DATABASE_SCHEMA` 选择 schema，默认值为 `mailbox`。[连接初始化](../core/adapters/postgres/database.py)会创建缺失的 schema 和表。推荐预先为应用准备独立的 schema，令应用账号具备相应表的创建与升级权限。旧版 `TEAM_DB` 文件路径不再生效。框架保留原有 SQLite 文件，不会读取、删除或自动导入其中的历史记录。

使用 FastAPI 时，向 `create_app` 传入无参 `storage_factory`。每次进入应用生命周期，[宿主](../app/bootstrap/resources.py)创建一个新的存储实例，并在团队停止或启动失败时调用它的 `close()`。传入工厂后，宿主跳过默认 PostgreSQL 驱动的构造。下面沿用前文的 `team`，展示如何在工厂内部选择驱动。

```python
from app import create_app
from app.settings import RuntimeSettings
from core.adapters.postgres import PostgreSQLStorage
from core.runtime.storage import Storage

settings = RuntimeSettings.from_env()


def make_storage() -> Storage:
    return PostgreSQLStorage(settings.database_url, schema=settings.database_schema)


app = create_app(team=team, settings=settings, storage_factory=make_storage)
```

更换数据库时，让工厂创建自己的 [Storage](../core/runtime/storage.py) 实现，驱动自行读取其连接参数并装配文件后端与配额。若使用 Redis 总线，请设置独立且稳定的 `TEAM_NAMESPACE`，同一团队的 worker 保持一致，避免总线按默认 PostgreSQL 连接信息推断命名空间。直接运行脚本时，将工厂创建的实例传入 `team.open(store, model)`，由脚本自行关闭。

| 职责 | 新驱动需保持的语义 |
| --- | --- |
| [受理与查询](../core/features/session/ports.py) | 同会话活动根互斥、重复请求复用回执、一致快照。可实现 `SessionWindowReader` 控制长会话读取量 |
| [工作与协助](../core/runtime/storage.py) | 条件领取、租约校验、过期持有者失效。实现 `assistance_policy(job, policy)`，按持久化的原分工、计划步骤和当前团队策略限制授权。协助结论或追问与原申请方重新入队一起提交，内部追问不进入人机交互表 |
| 信箱与审批 | 投信、收件工作和附件关系原子提交。保存回信投递时间 `reported_at`，领取与读信共用[收信策略](../core/features/mailbox/batching.py)。收信检查点与已读标记原子提交。用 `commit_approval` 核对原始调用并保存本地变更回执 |
| [执行追踪](../core/contracts/tracing.py) | 实现 `record_trace(job, kind, content, **options)`，校验执行权或对应的等待状态，按根任务与事件键去重。历史查询支持按 `seq` 增量读取，复用[公开字段和脱敏规则](../core/adapters/history.py) |
| [文件](../core/features/workspace/ports.py)与[记忆](../core/features/memory/ports.py) | 先验证归属与范围，再读取数据。文件回收不得影响活动引用。启用记忆后需支持后台领取、手动优先和遗忘保护。启用语义检索时还需要 [MemoryIndexQueue](../core/features/memory/ports.py) 与记忆写入同事务登记 |

适配新驱动后，可参考[测试工厂](../tests/support/postgres.py)为用例提供隔离环境，运行[多连接竞争](../tests/storage/test_postgres_concurrency.py)、[中断恢复](../tests/features/test_interactions.py)和[计划授权](../tests/features/test_plan_assistance.py)回归。依赖 PostgreSQL SQL 语法的故障注入与造数步骤需要按新驱动调整。

### 驱动边界

框架只在团队装配时解析[记忆能力](../core/features/memory/resources.py)。各模块按需依赖 `TraceWriter`、`MessagePageReader`、`PagedDispatch` 等小接口。脚本可继续通过 `from core.adapters.postgres import PostgreSQLStorage` 打开存储。提取和冲突模型位于 [记忆模块](../core/features/memory/agents/)。

| PostgreSQL 子模块 | 职责 |
| --- | --- |
| [database.py](../core/adapters/postgres/database.py) 与 [migrations/](../core/adapters/postgres/migrations/) | 连接池、事务、锁顺序、连接检活和有版本的建表脚本 |
| [execution/](../core/adapters/postgres/execution/) | 受理、工作项、租约、交互、状态、消息分页与执行日志 |
| [mailbox/](../core/adapters/postgres/mailbox/) | 角色地址、信箱、事务投递记录、协助和计划 |
| [memory/](../core/adapters/postgres/memory/) | 长期记忆、提取与索引队列、历史片段、访问记录 |
| [workspace/](../core/adapters/postgres/workspace/) | 原件元数据、授权、配额及过期回收 |

[工作单元入口](../core/contracts/work.py)让驱动将一个完整同步操作交给工作线程。事务、读写和保存点共享该线程借出的连接。新驱动应保持单次提交内的操作在同一线程和连接完成，禁止将一个事务拆成多个独立的异步调度。调用模型、等待用户或推送事件前要退出事务。已有的同步脚本仍可使用 `transaction()`。

### 目录示例

为长期记忆增加一种检索策略时，从 [memory](../core/features/memory/) 开始。只有需要新增持久化或接入厂商时，才改对应驱动。

```text
core/features/memory/
├── models.py       记忆、历史片段、提取及索引任务
├── ports.py        读写、检索、冲突判断和访问统计的接口
├── module.py       装配服务、启动和关闭后台任务
├── resources.py    存储能力校验
├── service.py      按任务绑定用户与角色，确认读取结果
├── tools.py        模型可见的操作与审批
├── history.py      只读的历史问答检索
├── policy.py       内容校验和有效期
├── conflicts.py    判断候选和审批范围
├── retrieval.py    混合排序与访问衰减
├── semantic.py     异步向量检索和投递
├── agents/         无状态的摘录与判别
└── workers/        提取及索引任务消费者
```

### 内部导入迁移

`main:app`、`from core import TeamApp, MemberRegistration, Operation` 和 `from core.adapters.postgres import PostgreSQLStorage` 继续有效。下表中的旧内部路径已移除，脚本请改用右侧路径。

| 旧入口 | 新入口 |
|---|---|
| `from api import create_app`、`uvicorn api:app` | `from app import create_app`、`uvicorn app:create_app --factory` |
| `config`、`bootstrap`、`service` | `app.settings`、`app.bootstrap`、`app.service` |
| `service.ConversationService`、`service.create_team_service` | `core.AgentScopeSessionManager`、`core.create_team_service` |
| `core.runtime.bus`、`core.runtime.redis_bus`、`core.runtime.postgres_storage` | `core.contracts.bus`、`core.adapters.bus.redis`、`core.adapters.postgres` |
| `core.ports.storage` | 聚合接口用 `core.runtime.storage`，独立能力用对应功能目录中的 `ports` |
| `core.domain.jobs`、`core.schemas` | `core.contracts.jobs`、`core.contracts.sessions` |
| `core.memory`、`core.orchestration`、`core.agents.mailbox` | `core.features.memory`、`core.features.orchestration`、`core.features.mailbox` |
| `core.agents.state_codec`、`core.agents.model_calls` | `core.sdk.state_codec`、`core.sdk.model_calls` |

## 替换实现

- 自定义 [Agent 工厂](../core/runtime/engine.py) 使用 `configure_agent(job, bus) -> AgentConfiguration`。从旧版迁移时移除第三个参数 `wake`。调度通知由会话层和运行时管理，`bus` 仍用于发布进度。
- 自行装配正式专家时，参考 [MemberRegistration.configure](../core/team/member.py)。创建 [MemberMailbox](../core/features/mailbox/tools.py)，用 `mailbox.tools()` 注册追问工具，把同一对象传入 `AgentConfiguration(mailbox=mailbox, ...)`。更新角色提示词，引导模型输出结论，不要把运行时方法 `report_to_requester` 注册为模型工具。
- [AgentScopeSessionManager](../core/team/assembly.py) 为自定义 Agent 工厂装配默认执行器、快照读取器、查询和事件对象。替换执行器时实现 [JobRuntime](../core/features/session/ports.py) 并直接构造 [SessionManager](../core/features/session/manager.py)。可执行示例见 [交互测试](../tests/features/test_interactions.py)。
- [冲突范围](../core/features/memory/ports.py)由驱动提供版本摘要并在同一写事务内复核。旧驱动可显式关闭 `detect_conflicts`。历史检索启用时需要提供 [HistoryStore](../core/features/memory/ports.py) 和成功任务投影，访问排序通过[可选统计接口](../core/features/memory/ports.py)接入。
- [存储协议](../core/runtime/storage.py) 将查询、受理、调度和投信分开。新增存储可复用 [BaseJobStorage](../core/adapters/base.py) 的租约和取消检查。驱动需提供能保护读后写的事务、检查点和结算方法，并实现所使用的存储协议。
- 新增总线可继承 [ConversationBus](../core/contracts/bus.py)，实现 `_publish` 和 `_read`。基类统一事件标识、快照、心跳和订阅清理，驱动处理消息保存和游标。通过 `team.open(..., bus_factory=...)` 注入。
