# 快速上手 · 让两位专家 Agent 核查一张工单

[返回首页](../README.md) · [信箱与调度](architecture.md) · [执行模式](execution.md) · [审批与恢复](interactions.md)

默认示例启动一个本地网页、一支 Agent 团队和一个通过标准输入输出通信的 MCP 服务。示例包含两位专家 Agent。生产调度员负责工序，物料管理员负责库存。船厂数据随代码提供，模型推理需要有效的百炼 API Key，会产生模型调用费用。

## 1. 启动服务

云服务器推荐使用 [Docker Compose 部署](deployment.md)，默认端口 8010。以下是本地 Python 运行方式，默认端口 8000。

准备 Python 3.11 或更高版本和可用的 PostgreSQL 16/17 数据库。用户需要能建立独立 schema 并读写相应的表。首次运行先克隆仓库，已有本地副本时直接进入项目根目录。

```bash
git clone https://github.com/lifh1998/mailbox-agents.git
cd mailbox-agents
```

按操作系统选择下面一组命令。已有虚拟环境和依赖时可以跳过前两行。

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:TEAM_DATABASE_URL = [System.Net.NetworkCredential]::new('', (Read-Host 'PostgreSQL 连接串' -AsSecureString)).Password
$env:TEAM_DATABASE_SCHEMA = 'shipyard'
$env:DASHSCOPE_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host '百炼 API Key' -AsSecureString)).Password
.\.venv\Scripts\python.exe main.py
```

**macOS / Linux（Bash）**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
read -rsp "PostgreSQL connection string " TEAM_DATABASE_URL
export TEAM_DATABASE_URL TEAM_DATABASE_SCHEMA=shipyard
read -rsp "DASHSCOPE_API_KEY: " DASHSCOPE_API_KEY
export DASHSCOPE_API_KEY
.venv/bin/python main.py
```

打开 [对话页](http://127.0.0.1:8000/) 或 [交互式 API 文档](http://127.0.0.1:8000/docs)。端口冲突时可以给 `main.py` 追加 `--port 8010`。同一模型服务下可通过 `DASHSCOPE_MODEL` 覆盖[默认模型](../app/settings.py)。密钥由[启动模块](../app/bootstrap/credentials.py)读取，不要将其写入代码或提交到 Git。

默认演示身份是 `local-user`。可以在左侧填入不同用户 ID，使用相同会话名分别测试。此功能只区分数据归属，没有登录验证。右上角的[工作空间](workspaces.md)提供文件、可用容量和下载入口。需要计算报告时请参考 [Python 沙箱配置](sandbox.md#启用关闭与排错)。

试用[只读专家协助](assistance.md)时可以点击「专家协助」，选择 ReAct 发送。在执行日志中区分正式分工与专家补查。切换到 Plan 后，可以展开计划步骤查看哪些专家获准补查。只有实际发起的请求才会出现在协助记录里。看到「已向申请方追问」时，问题由发起补查的专家处理。需要用户回答时，页面会另行显示澄清卡片。

## 2. 在同一会话中试三轮

以下预期基于 MCP 服务刚启动、没有其他会话操作库存的情况。示例按钮只会填入输入框，确认问题和模式后点击发送。

### 第一轮 · Plan 并行核查

> 请分别核查 WO-2401 的生产进度和备料情况。根据两边的结果，判断能否进入下一道工序。

观察左侧计划，在聊天区展开「执行过程」里的专家回信。生产调度员应查到 B21 分段已完成 3/5 道工序，尚需确认坡口尺寸和质检签字。物料管理员应查到 PLATE-08 需求 36 块，库存 32 块中有 4 块已分配给 WO-2402，可用 28 块，缺口 8 块。

### 第二轮 · ReAct 发起预留

> 请将 WO-2401 的 PLATE-08 钢板预留总量设为 10 块。

核对审批卡中的工单、物料、单位和总量。可以先刷新页面，确认卡片仍在，再点击同意或拒绝。若选择拒绝，本次写入跳过。需要重新申请时请在本轮结束后再发一次指令。

### 第三轮 · 自动选择执行模式并复查

> 重新查询 WO-2401 的钢板预留、可用量和缺口。为什么预留之后缺口可能没变？

| 上一轮结果 | 本单已预留 | 共享可用量 | 本单缺口 |
|---|---:|---:|---:|
| 拒绝 | 0 | 28 | 8 |
| 批准并写入成功 | 10 | 18 | 8 |

缺口按 `max(0, 需求量 − 本单已预留 − 共享可用量)` 计算。预留只是将 10 块从共享可用库存转到本单名下，仓库没有新增钢板。可在「执行日志」查看调用参数、返回和最终回执。

## 3. 数据与权限

| 角色 | MCP 工具 | 权限 |
|---|---|---|
| 生产调度员 | `list_work_orders`、`get_work_order` | 只读 |
| 物料管理员 | `get_material_status` | 只读 |
| 预留工具内部 | `check_reservation` | 只读预检，不直接开放给模型 |
| 物料管理员 | `reserve_material` | 目标合法且有变更才申请审批，执行时加锁复核 |

预留按正整数总量覆盖原值，可以上调或下调，暂不支持清零。上限为需求量与「本单已预留 + 可用量」中的较小值。预检不锁定库存，其他会话可能在审批期间占用库存。实际是否写入以 MCP 返回的 `ok` 和 `changed` 为准。

工单、用料清单、库存和预留初值在 [MCP 服务端](../shipyard/mcp_server.py)。同一次运行的所有会话共享一份内存库存，重启重置。示例使用单个 worker。审批由 AgentScope 在应用内触发，直接调用本地 MCP 进程的客户端需自行实现授权。

框架将会话、任务、审批与文件元数据保存在 PostgreSQL，文件原件由独立存储后端管理。请将数据库及原件分别备份。旧 SQLite 文件不会被读取或删除，当前版本不自动导入旧记录。

## 查看执行日志

每轮提问下方会自动展开执行过程。可以逐步查看分工、专家回信、工具参数和结果，也可以手动收起。需要回答问题或审批时，操作卡片会独立显示。整轮成功后，执行过程自动收起，聊天区保留提问和最终答复。点击该轮的「执行过程」即可回看，刷新页面后也能展开。

聊天区与右上角的「执行日志」都能展开角色分支。多角色协作时，可以点「只看结构」查看委派和协助关系，再点某个分支查看步骤。专家请求的只读协助挂在该专家下面，Leader 重新收信时单独显示。遇到「重试后成功」，展开即可分别查看原尝试和纠正结果。

「执行日志」默认按调用层级展示，可以选择历史任务并按角色筛选。排查一项迟迟未完成的查询时，可以按以下顺序查看。

1. 用「普通」和「时间顺序」查看分工、回信、协助和审批。看到「等候回信」时，检查还有哪些专家未完成。一次「读取信件」可能合并了[多封回信](architecture.md#react-和-plan-如何共用信箱)。
2. 切换到「调试」和「调用层级」，展开执行项，查看模型用量、工具参数与返回、错误和耗时。同名工具的多次调用按操作标识分别展示。模型用量未上报时，不能据此推算费用。
3. 断线后重新连接，已打开的日志会[增量补拉](api.md#事件与重连)。旧记录缺少操作标识时单独显示，缺失的耗时不会补算。

调试视图沿用相同的数据权限。日志不采集系统提示和模型思考块，记忆工具仅展示调用和状态，文件写入正文与执行代码只记录大小。大结果通过[快照预览](artifacts.md)查看。常见凭证字段会被掩码，其他公开输出仍可能包含业务数据，分享前请检查。

## 常用配置

| 变量 | 作用 |
|---|---|
| `DASHSCOPE_API_KEY` | 百炼按量计费 API Key。Windows 本机也支持已有加密凭据文件 |
| `DASHSCOPE_MODEL` | 指定可用的百炼模型。请确认该模型支持工具调用和结构化输出 |
| `TEAM_DATABASE_URL` | PostgreSQL 连接串，例如 `postgresql://user:password@localhost:5432/mailbox`，实际凭证请保留在私有配置中 |
| `TEAM_DATABASE_SCHEMA` | 默认 mailbox。不同团队应使用不同 schema |
| `TEAM_NAMESPACE` | 可选，给相互独立的部署指定不同的 Redis 和文件命名空间 |
| `TEAM_MEMORY` | 默认关闭。设为 `on` 开启[跨会话记忆](memory.md)，自动提取会增加模型调用。只需手动记忆时同时设置 `TEAM_MEMORY_AUTO_EXTRACT=off` |
| `TEAM_BUS` | 默认 `memory`，也可选 `redis` |
| `TEAM_REDIS_URL` | 选择 Redis 时使用，默认 `redis://127.0.0.1:6379/0` |
| `TEAM_WORKERS` | 默认 1。船厂示例依赖进程内库存，只能配置一个 worker |

若只需内置 Leader，可单独运行 `.venv/Scripts/python.exe -m uvicorn app:create_app --factory --port 8001`，请将 `TEAM_DATABASE_SCHEMA` 切换为独立的 `leader_only`。通用入口支持 Redis 总线，多进程时同时设置 `TEAM_BUS=redis`、`TEAM_WORKERS` 和对应的 Uvicorn `--workers` 数量。用 `TEAM_REDIS_URL` 指定连接。

网页和 API 面向本地演示。对外部署时，请先[启用身份验证](deployment.md#身份验证)，并按业务需要补充操作授权和持久化库存。
