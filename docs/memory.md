# 跨会话长期记忆

[返回首页](../README.md) · [快速上手](getting-started.md) · [上下文压缩](execution.md#上下文与压缩) · [记忆生命周期测试](../tests/test_memory.py)

用户在一个会话里要求“以后默认用表格展示结果”，并希望下次打开新会话仍然有效。会话摘要只在原会话内延续。长期记忆把这类约定单独登记，后续按用户、角色和问题选择相关条目。它也能记录过去发生过的操作，但当前库存、项目进度和本次授权仍需重新核实。

仅使用手动记忆时，用户能逐条审批写入。启用自动提取后，系统也会在后台保存符合条件的偏好、事实和历史事件，无需逐条批准。两种情况都可以在新会话中查询和遗忘。

## 记忆与历史对话

跨会话查询检索的是已保存的记忆条目。完整聊天和执行日志按会话保留，`recall` 不会在所有历史消息中全文检索。上下文摘要只延续本会话。需要查询实时库存、工单进度或审批状态时，仍要核对本次工具回执。

## 先试手动保存

功能默认关闭。按[启动说明](getting-started.md)准备虚拟环境、模型密钥与指向测试库的 `TEAM_DATABASE_URL`。以下 PowerShell 命令使用独立的 PostgreSQL schema，先关闭自动提取，方便确认每次写入来自哪条操作。

```powershell
$env:TEAM_DATABASE_SCHEMA = "memory_demo"
$env:TEAM_MEMORY = "on"
$env:TEAM_MEMORY_AUTO_EXTRACT = "off"
.\.venv\Scripts\python.exe main.py --port 8012
```

在[本地页面](http://127.0.0.1:8012/)选择 ReAct，分别发送以下请求。提示词用于引导模型，实际结果以审批卡、工具回执和跨会话查询为准。

| 用户与会话 | 操作 | 核对结果 |
| --- | --- | --- |
| alice / one | “请调用 remember，把‘分析报告先给结论，然后用表格列风险’存为用户共享偏好，主题用 report-format。” | 确认范围与内容后批准。拿到记忆编号。 |
| alice / two | “用 recall 检索 report-format，告诉我之前的报告偏好。” | 应能找到 one 保存的条目。 |
| bob / two | “列出我有关报告格式的长期记忆。” | 看不到 alice 的条目。 |
| alice / two | “将 report-format 改成‘简短问题只用一句话回答’，沿用相同主题与范围。” | 卡片同时显示旧内容和新内容。批准后沿用原编号并更新版本。 |
| alice / three | “找出 report-format 的编号，调用 forget 遗忘它。” | 批准后在另一个新会话查询，长期库中不再返回该条目。 |

取消或拒绝保存会跳过这次变更。若审批期间其他会话修改了对应条目，旧预览失效，需要按最新内容重新申请。记忆变更复用[本地审批事务](interactions.md#本地文件审批如何恢复)，用户批准后先保存再继续对话。已提交但尚未写回 SDK 状态的回执可以恢复。

## 哪些角色能看见

| 归属 | 读者 | 管理权限 |
| --- | --- | --- |
| 用户共享 `user` | 同一用户所有会话的 Leader 与专家 | 由 Leader 提请确认 |
| 角色私有 `agent` | 同一用户下相同稳定角色 ID 的执行者 | 由创建角色提请确认 |

Leader 也有自己的私有区，不能直接读取专家的私有条目。专家改名只要保留原角色 ID 即可延续记忆。名册升级规则见[专家身份](development.md#专家身份与升级)。后台消费者从原任务解析用户身份，模型只能选择当前角色允许的范围。

演示环境的 `user_id` 由客户端声明，任何人都可以填写已有 ID。对外提供服务前需要接入认证。同一团队的 worker 应使用相同的数据库、schema 和记忆策略。无关团队使用不同的 schema 或数据库，并分别控制数据库账号权限。

## 读取、写入与提取

```mermaid
flowchart TD
    Q[新请求或专家分工] --> R[按用户和角色筛选]
    R --> L[最近 500 条可见记忆]
    R -->|可选| S[语义检索]
    S -->|候选 ID 和版本| F[回查有效版本与权限]
    F --> K[合并排序与令牌预算]
    L --> K
    K --> C[本轮模型输入]
    C --> A[Leader 或专家执行]
    A -->|主动保存或遗忘| P[核对审批与条目版本]
    P -->|批准| M[(长期记忆)]
    A -->|成功根任务| J[登记后台提取工作]
    J --> E[无状态 Agent 摘录偏好和事实]
    J --> V[程序核对已确认的专家回执]
    E --> D[按来源校验、去重和遗忘检查]
    V --> D
    D --> M
    M --> R
    M -->|同一事务| T[版本化索引待办]
    T -->|异步写入或删除| I[(Milvus)]
    I --> S
```

### 四个内置工具

| 工具 | 参数与权限 |
| --- | --- |
| `remember` | 提供正文、类别、范围、稳定主题和重要度。默认角色私有。显式保存、修改均逐次审批。 |
| `forget` | 按记忆编号遗忘，审批前展示当前版本与原内容。 |
| `recall` | 以问题检索，可限定类别和条数。主动查询要求相关性命中。 |
| `list_memories` | 按最近更新时间分页列出可见记录。默认 10 条，最多 20 条。 |

ReAct 下 Leader 和专家按权限使用工具。Plan 下 Leader 在规划、复核、汇总阶段可以查询，不能发起记忆变更。需要管理用户偏好时用 ReAct。自动模式会提示模式选择 Agent 优先用 ReAct 处理此类请求。

### 自动召回

[检索器](../core/memory/retrieval.py)默认在最近 500 条有效可见记录中做字面匹配。启用 [Milvus](#启用-milvus) 后，`recall` 工具与自动背景共用混合检索。语义候选可以来自更早的会话。编码失败、超时或向量库离线时保留字面检索。

Leader 使用当前请求，专家使用收到的分工原文。自动召回可以带入长期偏好，其他类别需要命中。选出的条目带有时间和来源标记，作为独立的背景消息临时加入模型输入。预算不足时跳过条目，查询或令牌估算失败时保留原请求。当前请求优先，历史记忆不能授予工具、文件或审批权限。

### 自动提取

启用 `TEAM_MEMORY_AUTO_EXTRACT` 后，成功根任务结算时会登记一项后台工作。涉及 `remember` 或 `forget` 的根任务跳过自动提取，拒绝的变更不会从同一任务再次写入。工作在独立队列中执行，不占用用户会话的下一次提问。

- [记忆提取员](../core/agents/memory_extractor.py)只收到本轮问题和最多四条澄清回答。模型选择用户原文中的连续片段作为偏好或稳定事实，程序检查来源与长度。提取模型不接收整个 AgentState、其他会话历史或工具原件。
- 具备核验依据且 Leader 已确认收到的成功操作或无需变更的事件，可分别形成 Leader 与原专家的私有历史。没有依据的自由文本不会作为操作记录。每个根任务最多保存 8 条候选，核验事件优先。
- [后台消费者](../core/runtime/memory_worker.py)每秒检查工作。租约 120 秒，单次分析限时 60 秒，最多尝试 3 次。正常关闭会归还工作，异常退出后可在租约到期时重新领取。过期执行者不能覆盖新结果。
- 自动提取可能产生额外模型费用，结果也可能有误。任务答复结束和记忆提取完成存在时间差。必须立即跨会话生效的内容应主动保存并批准。

## 冲突、到期和遗忘

同一用户和角色范围内，稳定主题用于识别更新。同一正文规范化后去重。建议使用固定主题，例如 `report-format`。省略主题时按内容生成默认主题键，无法自动识别所有语义相近的表述。已经明确批准的记录优先于自动提取。冲突涉及两个不同的现有条目时拒绝隐式覆盖。

偏好和稳定事实长期保留，历史事件默认 90 天，临时背景默认 14 天。到期即从查询中排除。过期记录可能仍留在数据库中。遗忘会移除长期库中的有效条目，保留主题和正文的摘要值以及删除时的请求序号，阻止相同主题、相同正文和遗忘前已受理的旧提取重新写入。可以通过新的显式批准重新记住。

**遗忘只作用于长期记忆库。** 原对话、审批参数、Agent 状态、历史回答和备份可能仍然包含旧内容。执行日志隐藏记忆工具参数与返回正文。常见凭据检查不能识别所有敏感内容，请勿把密码、密钥或授权指令写入记忆。

## 启用 Milvus

**数据与费用**　开启后会将已有和新增的有效记忆送到百炼编码，包括自动提取关闭时经审批保存的条目。有可见记忆时，自动召回和主动查询也会发送检索文本。多个决策步骤可能各自触发编码。相关费用按百炼接口计收，不调用额外的重排模型。请只在允许这些内容出站时开启。

在服务器的 `~/.config/mailbox-agents/compose.env` 加入以下设置，然后执行 `bash deploy.sh release`。构建会安装可选依赖，先在独立环境完成测试，再启动应用。

```dotenv
TEAM_MEMORY=on
TEAM_MEMORY_AUTO_EXTRACT=off
TEAM_MEMORY_MILVUS=on
```

- **单进程**默认使用 [Milvus Lite](https://milvus.io/docs/milvus_lite.md)。Compose 将索引单独保存在 `memory-index` 卷，不对外映射向量端口，也不放入 Agent 文件工作空间。直接运行 Python 时先执行 `python -m pip install -r requirements-milvus.txt`，设置相同环境变量。默认路径为 `.demo-data/memory.db`，请为每个应用实例分配独占路径。
- **多进程或已有服务**可设置 `TEAM_MILVUS_URI` 为 Milvus 服务地址。需要认证时用私有配置提供 `TEAM_MILVUS_TOKEN`，不要将凭据写入地址或提交仓库。不同团队使用不同数据库或 schema，共享向量服务时确保 `TEAM_NAMESPACE` 可唯一标识各自的数据库。
- **只验收**可以运行 `TEAM_MEMORY_MILVUS=on bash deploy.sh verify`。验收镜像使用临时 Milvus Lite 和固定向量，不读取正式模型凭据。详细用例见[关键回归](testing.md)。

### 为什么保留两条检索路径

用户曾保存“轿车停在地库”，另一个会话问“汽车存放的位置”。词项可能完全不重合，语义召回可以补充候选。反过来，编号相近的记录即使语义接近也可能对应不同工单。

1. PostgreSQL 取当前用户共享和本角色私有的近期记录。Milvus 用用户与角色组合摘要、过期时间和可选类别预过滤。索引只保存向量、范围摘要、类别、有效期和版本化编号，不保存记忆正文、聊天原文或工具轨迹。向量仍按敏感数据保护。
2. 按余弦相似度取候选，最多 80 条。低于阈值的向量不提供语义权重。合并后按编号去重，过滤冲突编号，通用偏好仍可生效。字面匹配占 45%，字符三元组与语义相似度取较高值占 35%，重要性占 12%，时间占 8%。
3. [记忆服务](../core/memory/service.py)按 PostgreSQL 的用户、角色、有效期和版本复核，计数后再次核对选中记录。向量库旧命中不能绕过遗忘或修订。主动查询返回受限条数，自动背景另受令牌预算约束。

### 同步、重建与故障

[PostgreSQL 队列](../core/adapters/postgres/memory_index.py)和记忆变更同事务登记。首次启用回填有效条目，后续启动沿用进度。[索引消费者](../core/runtime/memory_index.py)独立于自动提取，按版本写入或删除。投递租约 120 秒，单次处理上限 30 秒。失败退避至最多间隔 5 分钟再试。审批提交后字面查找先可用，语义命中会有延迟。

- 遗忘、到期和修订立即受主库约束。旧向量在后台异步清理，关闭语义功能或服务离线期间可能保留。恢复相同目标后会处理积压。
- 若丢失索引卷或集合，用 `TEAM_MILVUS_REBUILD=on` 启动一次以重新登记有效版本，随后恢复为 `off`。持续开启会在每次启动重做编码。重建不会清空集合或删除其他团队的数据。
- 更换模型或维度会使用新集合。切换地址也会重新投递。旧索引目标不会自动销毁，永久退役前请确认没有使用方，按数据保留策略清理对应旧集合、投递记录和目标登记。
- 可在当前应用 schema 下只读检查待办。已同步且尚未过期的条目不计入到期待办。

```sql
SELECT target, count(*) FILTER (WHERE available_at <= EXTRACT(EPOCH FROM now())) AS due,
       count(*) FILTER (WHERE attempts > 0) AS leased_or_retrying
FROM memory_index_jobs GROUP BY target;
```

### 替换编码器与存储

默认用百炼 [qwen3.7-text-embedding-flash](https://help.aliyun.com/zh/model-studio/qwen3-7-text-embedding-flash) 和 512 维向量。向量化按输入 Token [计费](https://help.aliyun.com/zh/model-studio/model-pricing)，降低维度主要节省存储与检索开销。若要继续使用旧索引，应保留原模型、维度及地址。阈值是起始值，建议用业务同义问法、短问题、相近编号和无关问题一起验证，换模型后重新校准。短问题可能命中正确的第一名，分数却未达到阈值。

脚本可将 [SemanticMemory](../core/memory/semantic.py) 传给 `team.open(..., semantic=...)`。编码器、向量索引与事务队列分别实现 [DenseEncoder、MemoryVectorIndex、MemoryIndexQueue](../core/ports/memory_index.py)。自定义编码器应为新向量空间指定新的目标和集合，外部注入的连接由宿主关闭。同步 `MemorySession.recall` 仍只查本地，异步 `arecall` 与 Agent 的 `recall` 工具使用混合检索。原 `TeamApp(memory_encoder=...)` 继续控制字符特征的编码。

## 接入和配置

脚本可直接在团队定义中传入配置。使用已有数据库和模型调用 `team.open(...)`，后台消费者与团队共享启动和关闭过程。

```python
from core import Memory, TeamApp

team = TeamApp(memory=Memory(
    auto_extract=True,
    auto_recall=True,
    enable_tools=True,
    top_k=5,
    token_budget=1500,
))
```

[Docker Compose](../compose.yaml) 默认关闭 `TEAM_MEMORY` 和 `TEAM_MEMORY_AUTO_EXTRACT`。通过部署脚本启动时，在服务器的 `~/.config/mailbox-agents/compose.env` 中设置这两个开关，重新创建应用容器后生效。仅打开总开关时，手动管理和自动召回可用，自动提取仍关闭。

下表列出直接运行 Python 入口的默认值，修改后重启。显式传入的团队配置优先。关闭前先完成已有记忆审批，各 worker 保持相同配置。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `TEAM_MEMORY` | off | 总开关。关闭不会删除已有记录 |
| `TEAM_MEMORY_AUTO_EXTRACT` | on | 成功任务完成后异步提取。开启时不回填旧历史，已登记的积压任务可以继续执行 |
| `TEAM_MEMORY_AUTO_RECALL` | on | 按相关性临时注入背景 |
| `TEAM_MEMORY_TOOLS` | on | 开放主动查询与经批准的管理工具 |
| `TEAM_MEMORY_TOP_K` | 5 | 默认召回条数，范围 1 至 20 |
| `TEAM_MEMORY_TOKEN_BUDGET` | 1500 | 自动召回的最大令牌数，含背景标记 |
| `TEAM_MEMORY_EPISODE_DAYS` | 90 | 新历史事件的有效天数 |
| `TEAM_MEMORY_TEMPORARY_DAYS` | 14 | 新临时记忆的有效天数 |
| `TEAM_MEMORY_MILVUS` | off | 开启语义检索，要求总开关开启，Compose 需重建镜像 |
| `TEAM_MILVUS_URI` | 本地 .db 路径 | Lite 路径或私有 Milvus 地址 |
| `TEAM_MILVUS_TOKEN` | 空 | 远端认证信息，Lite 无需填写 |
| `TEAM_EMBEDDING_MODEL` | qwen3.7-text-embedding-flash | 可显式指定 text-embedding-v4。仅影响记忆编码，聊天与自动提取沿用对话模型 |
| `TEAM_MILVUS_DIMENSION` | 512 | Flash 支持 256、512、768、1024 维 |
| `TEAM_MILVUS_MIN_SCORE` | 0.55 | 语义候选最低余弦相似度，范围 0 至 1 |
| `TEAM_MILVUS_TIMEOUT` | 2 | 语义召回总超时秒数，大于 0 且不超过 30 |
| `TEAM_MILVUS_REBUILD` | off | 重新投递当前索引中所有有效记忆 |
