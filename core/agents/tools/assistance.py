"""由内部调度器回答的外部工具。模型只描述所需资料，不指定收件会话或工作项。"""

from agentscope.event import ExternalExecutionResultEvent
from agentscope.message import ToolResultBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import ToolBase

from core.domain.assistance import ASSIST_TOOL, AssistanceRequest, AssistanceResult, CommunicationPolicy
from core.domain.interactions import Pause
from core.domain.jobs import Job
from core.ports.storage import Storage


class RequestAssistance(ToolBase):
    name = ASSIST_TOOL
    description = (
        "请求获准专家补查本分工必需的只读信息。agent 使用名册中的角色 ID，objective 写清要查询的内容，"
        "可用 attachments 列出必要的结果 ID。请勿转发私有记忆、凭据或授权。系统会自动送回协助结果。"
    )
    is_external_tool = True
    # 请求会登记等待、分配预算。只读标记会走 SDK 的快速放行路径，
    # 跳过下面针对目标、附件和预算的逐次检查。只读约束由协助方另行实施。
    is_read_only = False
    # 同一轮生成多个请求时，SDK 每次只将一个调用置为 SUBMITTED。
    is_concurrency_safe = False

    def __init__(self, job: Job, store: Storage, policy: CommunicationPolicy, targets: frozenset[str]):
        super().__init__()
        self._job = job
        self._store = store
        self._policy = policy
        self._targets = targets
        self.input_schema = AssistanceRequest.model_json_schema()
        self.input_schema["properties"]["agent"]["enum"] = sorted(targets)

    async def check_permissions(self, tool_input, context) -> PermissionDecision:
        try:
            request = AssistanceRequest.model_validate(tool_input)
            if request.agent not in self._targets:
                return PermissionDecision(behavior=PermissionBehavior.DENY, message="该角色不在协助范围内。")
            for result_id in request.attachments:
                self._store.artifacts.get(self._job, result_id)
        except ValueError:
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="协助参数无效或附件不可用。")
        if not self._store.assistance_available(self._job, self._policy):
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="本次任务无法继续发起协助。")
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="等待内部只读协助。")


def assistance_event(pause: Pause, response: dict) -> ExternalExecutionResultEvent:
    # 回传成功表示已获得明确答复。业务是否完成由内容中的 status 表达，永远不能充当写入证据。
    result = AssistanceResult.model_validate(response)
    block = ToolResultBlock(
        id=pause.tool_call_id, name=ASSIST_TOOL, output=result.model_dump_json(), state=ToolResultState.SUCCESS,
    )
    return ExternalExecutionResultEvent(reply_id=pause.reply_id, execution_results=[block])
