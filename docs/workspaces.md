# 四级工作空间与 Python 分析

[首页](../README.md) · [快速上手](getting-started.md) · [工具结果](artifacts.md) · [接口](api.md)

假设两位演示用户都打开 `team-001`。用户 A 的生产调度员可以把私有快照投递给本会话的 Leader。Leader 可以计算统计结果，随后由用户批准将统计报告共享给自己的其他会话。原始输入的权限不随报告一起扩大。

## 先试一次

先按[启动说明](getting-started.md)安装项目依赖、配置百炼密钥。分析后端使用 [wasi-python](https://pypi.org/project/wasi-python/) 和 [Wasmtime](https://docs.wasmtime.dev/security.html)。沙箱依赖有单独的版本和哈希清单。以下命令在激活的虚拟环境中运行。

```powershell
python -m pip install -r requirements-sandbox.txt
$env:TEAM_SANDBOX = "wasi"
python main.py
```

首次调用会编译 WebAssembly 模块，可能需要约一分钟。模块在进程内复用，Python 实例和变量每次重新创建。打开[对话页](http://127.0.0.1:8000/)，输入用户 ID 和会话 ID 后点击「打开」。推荐用 ReAct 分轮体验。

1. 在 `alice` 的 `demo-1` 发送「请用 write_file 私有保存 orders.json，内容为 [2, 5, 8]。用 execute_python 读取它，计算总和与平均值，使用 emit 保存为 report.json，告诉我文件 ID。」
2. 在「工作空间」查看用量、受保护字节与可见文件。下载报告，核对总和 15、平均值 5。
3. 发送「请把刚才的 report.json 作为正式交付，共享到我的所有会话。」核对审批卡中的文件 ID 和范围后批准。
4. 在 `alice` 的 `demo-2` 打开工作空间。应能看到报告，原始输入仍在原会话。切换到 `bob`，即便会话同名也不应看到这些文件。

**身份边界**　当前版本信任客户端声明的 `user_id`，没有密码、令牌或身份认证。知道其他用户的 ID 就能选择该身份。只适合可信本地演示。部署到不可信环境前，需让服务端从登录态取得用户标识，并对下载、订阅和业务工具执行访问控制。船厂示例库存仍由整个 MCP 进程共享。

## 可见性和保留时间分开管理

| 作用域 | 默认读者 | 跨轮使用 |
| --- | --- | --- |
| `task` | 当前根任务中的创建角色及明确收到附件的角色 | 根任务结束后立即失去读取权，不能收藏或扩大范围 |
| `agent` | 同一用户、同一会话中的创建角色及已确认收信的角色 | 允许跨任务，普通工具结果和新建文件默认使用 |
| `session` | 当前用户当前会话的所有角色 | 允许跨任务，不跨会话 |
| `user` | 同一个用户在不同会话中的角色 | 允许跨会话，其他用户不可见 |

会话面板只显示当前 Leader 可以访问的持久文件。使用量是整个用户的合计，因此可能大于面板中所有文件的大小。信件正文提及编号不会授权。文件名只用于展示，读取依据不透明的结果 ID。相同文件名可以对应不同版本。

## 内置工具

| 工具 | 用途与约束 |
| --- | --- |
| `list_files` | 分页列出可用文件和容量，每页最多 12 个 |
| `read_result`、`query_result` | 方案 A。已有快照时可使用，支持搜索、过滤、排序与聚合 |
| `write_file` | 使用逻辑文件名和文本新建私有中间文件，可指定 `scope="task"`，不覆盖旧文件 |
| `execute_python` | 方案 C。按别名载入授权文本，返回标准输出和可选文件。一次调用只能生成一份产物 |
| `pin_file` | 创建角色申请收藏或取消收藏，需逐次批准。取消收藏后原有到期规则仍适用 |
| `share_file` | 创建角色申请扩大到 `session` 或 `user`。中间文件可通过 `deliverable=true` 同时转为正式交付。需批准 |

普通筛选优先使用固定查询工具。ReAct 的 Leader 和专家可以在已配置的能力范围内调用工具。Plan 的 Leader 在规划、复核和汇总阶段只允许目录、查询及已启用的计算动作，具体发布或收藏由创建文件的角色在其原会话处理。计算产物不能代替业务写入凭据。

对同一文件，授权方变更可见范围或收藏状态时需要新的审批。普通收件人不能继续扩大原件的作用域。当前界面提供只读查看和下载，文件管理通过对话发起。生命周期支持业务接入方登记上传类型，本版网页未提供本地文件上传。

## 沙箱中的代码

模型在 `files` 参数中填写输入别名到结果 ID 的映射，例如 `{"orders": "res_…"}`。框架只向本次计算传入已授权、经过常见凭据掩码处理的文本副本。以下代码运行在来宾解释器中，`inputs` 与 `emit` 由运行时提供。

```python
import json

orders = json.loads(inputs["orders"])
stats = {"sum": sum(orders), "avg": sum(orders) / len(orders)}
print("已汇总", len(orders), "行")
emit(stats)
```

`output_name` 指定逻辑文件名。程序记录来源 ID，有任一输入属于任务临时文件时，产物也限制在当前任务内。未调用 `emit` 时返回简短标准输出，超出内联展示长度会转为文件。超过沙箱上限、超时或执行失败时不登记部分结果。支持纯文本和 JSON，不直接导出二进制文件。

沙箱不挂载宿主目录，不传入宿主环境或网络能力。Python 变量不跨次保留。程序从受限输出中取回数据，所有宿主侧写入和授权仍经过文件服务。工具日志省略代码及写入正文，原始任务、对话和状态快照仍可能包含这些数据。默认存储为本地明文，常见字段掩码不保证覆盖所有敏感信息。

## 空间不足时的处理顺序

每个用户默认拥有 **256 MiB** 逻辑额度。按文件原件的 UTF-8 字节统计，不包含数据库、日志、备份和写入中的临时文件。宿主机仍需保留写新文件的可用空间。单件上限和读取配额沿用[快照配置](artifacts.md)，一次 Python 调用也计入本轮读取额度。

预计写入后达到 **90%** 时，系统尝试把使用量降到 **75%**。同一优先级按最久未读的文件优先清理。

1. 已过期且未受保护的文件。
2. 已结束任务的临时文件。
3. 未收藏的分析中间文件。
4. 可回收的普通工具快照。

**始终保护**已收藏的文件、正式交付、上传类型和独立保存的审批凭据。当前任务产生的文件、读取和计算依赖、信箱附件、待执行计划引用与待审批的管理对象在任务执行期间受保护。单纯浏览目录不会占住所有历史文件。普通文件默认保留 7 天，压力回收可以提前删除未受保护的文件。

低水位是尽力目标，100% 是硬上限。假设用户已用 230 MiB，其中有 220 MiB 受保护，再写入 40 MiB，即使删完普通文件仍会超出 256 MiB。此时存储抛出 `ArtifactQuotaExceeded`，工具返回 `quota_exceeded`，不会为了注定失败的写入删除旧文件。

文件写入和元数据提交分开，最终在 SQLite 写事务中再次核算并确定回收对象，防止多个工作进程重复花掉剩余额度。物理删除失败时由后续孤儿清理重试。文件过期不会抹除历史日志和已保存的预览。

## 配置与扩展

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TEAM_USER_QUOTA_BYTES` | 268435456 | 每用户文件总量上限 |
| `TEAM_QUOTA_HIGH`、`TEAM_QUOTA_LOW` | 0.90、0.75 | 触发阈值和目标阈值 |
| `TEAM_SANDBOX` | auto | 安装指定版本后开放计算。off 禁用，wasi 强制要求后端可用。不会回退到宿主 Python |
| `TEAM_PYTHON_ROLES` | 未设置 | 允许所有角色。可填 `leader,production,material` 等角色 ID 的子集 |
| `TEAM_PYTHON_TIMEOUT` | 10 | 单次来宾执行秒数，首次编译和排队不计入 |
| `TEAM_PYTHON_MEMORY_BYTES` | 268435456 | 来宾线性内存限制，不等于宿主进程内存上限 |
| `TEAM_PYTHON_INPUT_BYTES` | 16777216 | 单次输入字节上限，最多 8 个输入 |
| `TEAM_PYTHON_OUTPUT_BYTES` | 1048576 | 标准输出和产物的总量上限 |
| `TEAM_PYTHON_CONCURRENCY` | 1 | 每个应用实例同时运行的计算数 |

脚本接入时可传入 `TeamApp(workspace=Workspace(sandbox=WasiSandbox()))`，从 `core` 导入 `TeamApp` 和 `Workspace`，从 `core.adapters.sandbox` 导入 `WasiSandbox`。脚本未显式配置时保留原来的工具集合。网页应用由 [bootstrap](../bootstrap/resources.py) 自动装配。

- [沙箱接口](../core/ports/sandbox.py)与[WASI 后端](../core/adapters/sandbox.py)负责运行边界。
- [角色工作空间](../core/agents/workspace.py)与[内置工具](../core/agents/tools/workspace.py)负责授权输入、执行及产物登记。
- [文件目录](../core/adapters/sqlite/artifact_catalog.py)和[回收策略](../core/adapters/sqlite/artifact_retention.py)独立于具体文件后端。
- [HTTP 服务](../service/workspace_service.py)只提供当前会话可见文件的分页和下载。
