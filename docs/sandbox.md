# 用 Python 沙箱分析多份工具结果

[首页](../README.md) · [工具结果](artifacts.md) · [工作空间](workspaces.md) · [架构](architecture.md)

两份报表分别记录了工单的用料需求和已预留数量。用户想知道每张工单还有多少钢板需要预留。只看报表前几行，容易漏掉工单。把全部明细放进模型上下文，又要消耗大量令牌。可以让模型写出计算规则，由工作空间加载授权数据，交给沙箱逐单计算，最后只把简短结论和报告 ID 返回给 Agent。

## 什么时候需要执行代码

| 业务问题 | 首选工具 | 选择依据 |
| --- | --- | --- |
| 某张工单记录里有哪些字段，质检备注怎么写 | `read_result` | 选列、搜索、分页读取，只看需要的明细 |
| 一张明细表中各车间的工单总数是多少 | `query_result` | 对完整快照做过滤、分组和聚合，再对结果分页 |
| 需求表与预留表需要按工单号关联，负差额按零处理 | `execute_python` | 定义多表关联、异常数据校验和计算公式 |
| 当前库存能否满足预留要求 | 业务查询工具 | 先取最新库存。沙箱只能分析传入的快照 |

固定查询能完成的工作优先用查询工具，省去生成代码、编译和启动解释器的开销。需要修改库存时，仍由相应的业务工具执行并按规则审批。脚本输出不能充当写入凭据。

## 为什么把计算放进沙箱

模型为关联两张表生成的代码，只需要两份输入和一个输出。直接把项目目录交给脚本，会让这次计算同时接触到其他会话的文件、运行配置和数据库。这里将**读取、计算和保存**分开，文件访问权始终由工作空间检查。

```mermaid
flowchart LR
    A[Agent] -->|代码、文件 ID 和别名| W[工作空间]
    W -->|核验权限并读取| F[(结果存储)]
    F -->|原件| W
    W -->|代码与掩码后的文本副本| S[独立 WASI 实例]
    S -->|标准输出与可选报告| W
    W -->|登记报告与来源| F
    W -->|简短结论与报告 ID| A
```

例如，生产调度员和物料管理员分别用[信箱附件](artifacts.md#为什么通过信箱传附件)把两张表交给 Leader。确认收信后，Leader 可以把这两份文件指定为输入。即使它还能读取第三份文件，脚本也只能得到本次选中的两份文本。下一次计算需要重新选择输入，避免沿用上一次执行的变量。

## 运行一个可复查的例子

在项目根目录激活虚拟环境，先安装[基础依赖](../requirements.txt)，再执行 `python -m pip install -r requirements-sandbox.txt`。项目通过[版本与哈希清单](../requirements-sandbox.txt)固定沙箱依赖。首次运行需要编译 WebAssembly 模块，可能耗时约一分钟。

把下面整段代码交给项目的 Python 解释器运行。外层程序直接调用本地 [WasiSandbox](../core/adapters/sandbox.py)，无需模型密钥或运行中的服务。两份模拟数据都以工单号为键，统计同一规格钢板，单位为块。三引号内的代码运行在沙箱中。

```python
import asyncio
import json
from core.adapters.sandbox import WasiSandbox

inputs = {
    "demand": '{"WO-2401": 36, "WO-2402": 12}',
    "reserved": '{"WO-2401": 10, "WO-2402": 12}',
}
code = """
import json
demand = json.loads(inputs["demand"])
reserved = json.loads(inputs["reserved"])
if demand.keys() != reserved.keys():
    raise ValueError("inconsistent work orders")
remaining = {wo: max(qty - reserved[wo], 0) for wo, qty in demand.items()}
print(sum(remaining.values()))
emit(remaining)
"""
result = asyncio.run(WasiSandbox().run(code, inputs))
assert result.stdout.strip() == "26"
assert json.loads(result.output) == {"WO-2401": 26, "WO-2402": 0}
print(result.output)
```

`WO-2401` 的需求为 36 块，已预留 10 块，还需预留 26 块。`WO-2402` 的 12 块已全部预留。合计尚需预留 26 块，是否需要采购还取决于可用库存。两份数据的工单集合不一致时，脚本会停止，避免把缺失记录误当作预留量为零。

直接调用后端只得到 `stdout` 和 `output`，不会登记工作空间文件。要在对话中复现，可让 ReAct 模式的 Leader 用 `write_file` 分别保存上面两段 JSON 文本，再用 `list_files` 核对结果 ID。调用 `execute_python` 时应填写以下参数。

| 参数 | 示例取值 |
| --- | --- |
| `code` | 上面三引号内的脚本，省略外层程序 |
| `files` | `{"demand":"需求表结果ID","reserved":"预留表结果ID"}`，将两个值替换为实际 ID |
| `output_name` | `remaining.json` |

## 一次调用经过哪些检查

1. **装配工具。** [角色配置](../core/team/execution.py)按角色 ID 决定是否提供计算能力。ReAct 和 Plan 共用同一个工具。Plan 的 Leader 在规划、复核和汇总时，只能使用[本轮已启用的分析动作](../core/team/strategies/analysis.py)处理文件。
2. **申请执行名额。** [工具层](../core/agents/tools/workspace.py)绑定任务和实际调用 ID。通过参数检查后向沙箱申请名额。排队时只保留输入文件的别名与结果 ID，不加载文件。等待超时、排队被取消或队列已满都不扣读取次数。
3. **装载输入。** 获得名额后，[工作空间](../core/agents/workspace.py)复核任务执行权，扣一次根任务的读取额度，逐个检查文件是否可见、大小是否合规。读取时验证完整性并对常见凭据字段做[掩码处理](../core/domain/disclosure.py)。文件在等待期间失效时，装载会失败并释放名额。装载或计算失败也会消耗已扣的次数。
4. **执行代码。** [WASI 后端](../core/adapters/sandbox.py)校验代码和输入字节数，通过标准输入传递 JSON 编码的文本副本。脚本通过 `inputs[别名]` 读取字符串。JSON 文件需要先调用 `json.loads`。
5. **返回结果。** `print` 用于展示简短结论，工具最多内联 1,600 个字符。`emit(value)` 最多调用一次，提交 UTF-8 文本或可序列化为 JSON 的对象。若没有调用 `emit` 且标准输出过长，完整的掩码输出会转为文件。
6. **登记文件。** [结果存储](../core/adapters/postgres/artifacts.py)校验来源、任务租约及用户空间配额，为新文件分配结果 ID 并记录来源。默认作用域为 `agent`，可指定 `task`。只要有一个输入属于 `task`，产物也随任务结束失效。扩大发布范围或收藏持久文件都需要独立审批。

## 隔离边界

项目使用 [wasi-python](https://pypi.org/project/wasi-python/) 提供的 WebAssembly 版 CPython。[Wasmtime 的隔离机制](https://docs.wasmtime.dev/security.html)将程序可使用的外部能力限制在宿主显式提供的接口内。本项目没有向脚本挂载宿主目录、传入宿主环境变量、提供网络或开放业务工具回调。每次调用创建新实例，变量不会跨次保留。后续任务要复用结果，应保留文件 ID。

这套设计仍有三项边界。

- **数据可见性**由宿主决定。脚本可处理传入的全部文本，掩码仅覆盖部分常见凭据。代码、原始问题和工具内容可能保留在对话或状态快照中。本地演示的 `user_id` 没有登录验证。
- **资源限制**分别作用于等待队列和执行中的计算。工作空间在持有名额期间读取与解析文件，并在执行结束后释放名额。直接调用 `WasiSandbox.run` 也使用同一队列。来宾线性内存上限无法限制整个应用进程的内存。
- **结果正确性**取决于数据时点、单位和脚本逻辑。对关键指标应先检查关联键是否唯一、输入是否齐全，再抽取几项用 `read_result` 核对原始记录。

## 启用、关闭与排错

网页应用由[资源装配模块](../bootstrap/resources.py)读取[环境配置](../config.py)。在 PowerShell 中可用以下设置只给 Leader 和物料管理员开放计算。

```powershell
$env:TEAM_SANDBOX = "wasi"
$env:TEAM_PYTHON_ROLES = "leader,material"
python main.py
```

| 设置 | 默认值 | 生效范围 |
| --- | --- | --- |
| `TEAM_SANDBOX` | `auto` | 依赖版本匹配时启用。选 `wasi` 时依赖不匹配会阻止启动，选 `off` 时关闭计算 |
| `TEAM_PYTHON_ROLES` | 未指定 | 默认允许全部角色，指定时填逗号分隔的角色 ID |
| `TEAM_ARTIFACT_READ_LIMIT` | 32 | 每个根任务共享的读取、查询及计算次数 |
| `TEAM_PYTHON_INPUT_BYTES` | 16777216 | 最多 8 个输入。先检查原件总大小，再检查别名及掩码文本合计字节数 |
| `TEAM_PYTHON_OUTPUT_BYTES` | 1048576 | 标准输出与产物合计的字节上限，底层输出截断同样算失败 |
| `TEAM_PYTHON_TIMEOUT` | 10 | 来宾执行秒数，不含排队和首次编译 |
| `TEAM_PYTHON_MEMORY_BYTES` | 268435456 | 单次来宾线性内存上限 |
| `TEAM_PYTHON_CONCURRENCY` | 1 | 每个应用实例同时装载和执行的计算数 |
| `TEAM_PYTHON_QUEUE_LIMIT` | 8 | 最多等待的计算数。设置为 0 时，名额用完即拒绝新请求 |
| `TEAM_PYTHON_QUEUE_TIMEOUT` | 30 | 最长排队秒数，与执行时限分开计算 |

工具还限制脚本长度为 16,000 个字符，WASI 后端另有 32 KiB 的 UTF-8 字节上限。文件大小和用户存储配额另见[工作空间](workspaces.md)。

关闭沙箱或角色未获授权时，工具列表中不会出现 `execute_python`。仍可查询已授权快照。后端启动失败不会回退到宿主 Python。超时、输出截断、脚本异常或多次调用 `emit` 时，工具返回 `sandbox_error`，不提交部分产物。文件权限或读取额度问题返回 `workspace_error`。存储空间不足时返回 `quota_exceeded`，可缩小报告或先释放空间。

## 验证实现

运行 `python -m unittest discover -s tests -p "test_sandbox.py"` 可验证[沙箱契约和真实 WASI 执行](../tests/test_sandbox.py)，包括 pandas、隔离、取消和资源限制。未安装匹配依赖时，真实 WASI 测试会跳过。[工作空间工具测试](../tests/test_workspace_tools.py)覆盖授权和审批，[Plan 测试](../tests/test_plan_workspace.py)核对模型可选动作与工具能力。
