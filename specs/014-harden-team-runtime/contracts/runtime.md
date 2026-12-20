# 内核契约

- 读取合并信件不能隐式确认未就绪信件。旧无来源回信保守等待。
- 文件管理按工作项、交互轮次和原调用核对，重复恢复不得再次修改文件。
- 同一角色 ID 改名后保留持久身份。不同角色复用名称不得获得旧角色文件。
- 沙箱后端提供上下文管理的执行名额，保留直接调用 run 的兼容入口。WASI 默认等待上限 8 项、30 秒，等待时不读取文件。
- 公开文件用量仅反映用户空间。快照和历史接口保持原有字段。

## 驱动接入

| 接口 | 调用边界 |
| --- | --- |
| bind_roles / member_address / member_display | 调度开始前登记身份，ReAct 重试和 Plan 派发使用固定投递地址。名称只用于展示和决策 |
| LocalApprovalStore.commit_approval | 同步回调必须只做当前数据库的本地修改，返回短文本。验证当前批准和租约后执行，任何异常都回滚 |
| Sandbox.reserve | 先取得上下文，随后加载文件。WASI 只允许申请任务在该上下文调用执行函数一次。退出释放名额 |
| SessionWindowReader.session_window | 可选读取端口，返回活动根、最近结束的根、活动工作与已委派根标识。旧读接口使用兼容路径 |

内部凭据不计入 workspace 的 used_bytes 和 protected_bytes。宿主可用 ArtifactRetention.evidence_bytes 独立统计占用，不能据此推断物理磁盘剩余量。
