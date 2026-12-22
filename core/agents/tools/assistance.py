"""由内部调度器回答的外部工具。模型只描述所需资料，不指定收件会话或工作项。"""

from agentscope.event import ExternalExecutionResultEvent
from agentscope.message import TextBlock, ToolResultBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import ToolBase, ToolChunk
from pydantic import BaseModel, ConfigDict

from core.domain.assistance import (
    ASK_REQUESTER_TOOL, ASSIST_TOOL, AssistanceRequest, AssistanceResult, CommunicationPolicy,
)
from core.domain.disclosure import public_text
from core.domain.identity import AnswerText
from core.domain.interactions import Pause
from core.domain.jobs import Job
from core.ports.storage import Storage


class RequesterQuestion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question: AnswerText


class AskRequester(ToolBase):
    """临时协助的终结动作。收件人由原协助记录决定，工具自身不创建新的等待。"""

    name = ASK_REQUESTER_TOOL
    description = "缺少必要信息时单独调用。将一个具体问题返回发起协助的专家，结束本次协助。"
    input_schema = RequesterQuestion.model_json_schema()
    is_read_only = True
    is_concurrency_safe = False

    async def check_permissions(self, tool_input, context) -> PermissionDecision:
        try:
            RequesterQuestion.model_validate(tool_input)
        except ValueError:
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="协助提问仅接受非空问题。")
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="向发起协助的专家提问。")

    async def call(self, **kwargs) -> ToolChunk:
        question = RequesterQuestion.model_validate(kwargs).question
        return ToolChunk(content=[TextBlock(text=public_text(question))], state=ToolResultState.SUCCESS)


class RequestAssistance(ToolBase):
    name = ASSIST_TOOL
    description = (
        "请求获准专家补查本分工必需的只读信息。agent 使用名册中的角色 ID，objective 写清要查询的内容，"
        "可用 attachments 列出必要的结果 ID。请勿转发私有记忆、凭据或授权。"
        "若返回 need_information，content 是协助方需要你补充的问题。"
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
        if not self._store.assistance_available(self._job, self._policy, target=request.agent):
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="本次任务无法继续发起协助。")
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="等待内部只读协助。")


def assistance_event(pause: Pause, response: dict) -> ExternalExecutionResultEvent:
    # 回传成功表示已获得明确答复。业务是否完成由内容中的 status 表达，永远不能充当写入证据。
    result = AssistanceResult.model_validate(response)
    block = ToolResultBlock(
        id=pause.tool_call_id, name=ASSIST_TOOL, output=result.model_dump_json(), state=ToolResultState.SUCCESS,
    )
    return ExternalExecutionResultEvent(reply_id=pause.reply_id, execution_results=[block])
