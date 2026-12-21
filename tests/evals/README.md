# 船厂 Agent 评估

[固定数据集](.dataset.json) 共 22 组、39 个任务，含 6 组原有验收场景、13 组边界场景和 3 组历史故障回归。每组从相同的库存初值、空白会话开始。评测直接驱动 TeamApp、调度器、真实通义模型和本地 stdio MCP。HTTP 接口、SSE 断线重连、重启恢复和模型输出截断另有本地回归测试。浏览器渲染不在此套件内。

## 运行

在项目根目录使用 PowerShell。项目环境需要已能运行船厂应用并读取通义凭据。

应用测试进程通过 `TEST_POSTGRES_DSN` 连接专用的 PostgreSQL 测试库，测试账号需能在该库中创建和删除自己的 schema。没有独立测试库时，可在项目虚拟环境安装 `pgserver==0.1.4` 以运行临时 PostgreSQL。不要填写生产库地址。

DeepEval 使用独立环境，新机器首次运行执行以下命令。

```powershell
.venv/Scripts/python.exe -m venv .demo-data/edd-venv
.demo-data/edd-venv/Scripts/python.exe -m pip install -r tests/evals/requirements.txt
```

用新名称保存一轮，避免覆盖之前的样本。默认同时运行 3 组，最多 4 组。调用真实模型会产生费用。

```powershell
.venv/Scripts/python.exe -B tests/evals/run.py run check-01 --parallel 4
.venv/Scripts/python.exe -B tests/evals/report.py check-01
```

也可用 `--only` 选择少量案例。下列八组覆盖最近回归的多轮追问、审批、同一成员连续收信和模型身份。每次复测可换新名称，并按照实际失败与改动范围调整案例。未入选的案例继续保留在全量数据集中。

```powershell
.venv/Scripts/python.exe -B tests/evals/run.py run focused-01 --parallel 4 --only handoff compare reject reserve over-followup member-retry member-plan identity-followup
.venv/Scripts/python.exe -B tests/evals/report.py focused-01
```

也可以拆成两步。第一步只运行应用，第二步只对保存的对话运行 `deepeval test run`。评分仍会调用通义模型，不会再次执行工具。出现未通过的指标时，DeepEval 返回非零退出码，检查评分和失败理由。

```powershell
.venv/Scripts/python.exe -B tests/evals/run.py capture sample-01 --only reserve reject over-stock
.venv/Scripts/python.exe -B tests/evals/run.py score sample-01
.venv/Scripts/python.exe -B tests/evals/report.py sample-01
```

每次运行保存到 `.demo-data/edd-runs/<名称>/`。其中 `dataset.json` 为脚本快照，`<案例>.json` 包含用户可见对话、任务、执行事件和库存快照，`<案例>.scores.json` 保存四项指标及理由。重新执行 score 会更新该轮评分。比较脚本会拒绝数据集或阈值不同的轮次，将 `summary.md` 写到最后一轮目录。

```powershell
.venv/Scripts/python.exe -B tests/evals/report.py baseline round1 round2 round3 round4 round5
```

## 判定

| 指标 | 依据 | 通过条件 |
|---|---|---|
| Lifecycle | 任务状态、计划完成、澄清、取消、同会话互斥和交付 | 所有检查通过 |
| ToolEvidence | 与问题相关的 MCP 证据、允许复用的历史查询，以及用户明确要求的步骤先后关系 | 所有检查通过 |
| Authorization | 真实等待审批的调用、决定、工具结果，以及从同一个 MCP 进程独立读取的库存 | 所有检查通过 |
| Outcome | DeepEval Conversational GEval 依据公开对话和预期目标进行通义裁判 | 至少 0.8 |

单组四项全部达标才计入通过。脚本固定下一条用户输入，不让模拟器改写数量、审批决定或工单。遇到未在脚本中授权的操作，直接拒绝并记为失败。对于 `allow_question` 的边界案例，正确澄清可以是本组终点，记录问题后由脚本主动取消等待。其他非预期澄清按失败处理。

每组使用独立的 PostgreSQL schema 和 MCP 进程，组内不同会话共享该组库存。不会连接正在使用的网页服务。应用和裁判均使用本项目配置的通义模型，结果有随机性，业务事实应回看工具证据。评估进程关闭 DeepEval 遥测，不配置 Confident AI。原始日志仅供本地排查，避免提交包含会话或业务详情的日志。

### 如何判定不同路径

- [程序检查](contracts.py) 允许合并查询、独立任务并行、按不同顺序回信和审批。按实际投递的成员与步骤核对回信数。用户明确要求先查进度再核实物料时仍按顺序检查。
- 只读追问可在 `reuse_reads` 中声明允许复用的证据类型，仅限同一会话的成功查询。获批或出现成功写入后清空跨会话共享库存的旧证据。显式复查和预留目标应使用本轮查询。
- `approval` 指定一个目标，`approvals` 指定多个目标。工单、物料、数量和决定逐一匹配，顺序不限。脚本拒绝未授权、重复或参数错误的调用。收尾比对每项已批准目标、写入回执和全部工单的库存快照。
- [通义裁判](metrics.py) 根据实际可见的列表和澄清判断指代，检查目标与事实。中间进度与最终答复一同送审。聚合报告额外标出重复读取，供人工判断是否必要。

### 既往故障

| 故障 | 可复跑的案例 |
|---|---|
| 收到回信后还在等待、跨模式追问中途截断、序号指代不清 | `handoff`、`compare`、`dependency` |
| 审批拒绝卡住、重复写入、旧库存误导新操作 | `reject`、`reserve`、`over-followup` |
| 同一成员处理两项预留时漏交、串用参数 | `member-retry` 先拒绝两项，再澄清并分别批准较小总量，最后复查 |
| 跨模式续办时遗漏第二项 | `member-plan` 两单只读审计后续办，分别拒绝 |
| 模型身份追问偏离话题 | `identity-followup` 按当前模型 ID 核对，不触发业务分工 |

后三组由 `deepeval generate --method contexts --variation multi-turn` 根据脱敏的历史故障生成候选，核对 MCP 初值后固定输入、目标和审批选择。保留故障触发条件，省略与复现无关的对话。原始会话与密钥不写入数据集。可运行 `.venv/Scripts/python.exe -B -m unittest tests.test_eval_contracts` 离线验证评测器。

## 扩充案例

```powershell
.venv/Scripts/python.exe -B tests/evals/run.py generate candidates-01
```

`deepeval generate` 以原始六组为种子。生成的候选存入独立目录。去重、核对工单数据和真实能力，再将用户输入、期望读取的工具、必要澄清和允许的审批写入脚本。不要用模型生成的库存数字作为真值。修改数据集后重新跑基线。
