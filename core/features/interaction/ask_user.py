"""协调员用外部工具提问，收到用户答案后由原调用继续。"""

from agentscope.event import ExternalExecutionResultEvent
from agentscope.message import ToolCallState, ToolResultBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import ToolBase
from pydantic import ValidationError

from core.contracts.sessions import Clarification, PendingQuestion
from core.contracts.tools import ASK_USER_TOOL


class AskUser(ToolBase):
    name = ASK_USER_TOOL
    description = (
        "用户请求有关键歧义或明确要求先询问时，向用户提一个问题并等待回答。"
        "question 填完整问题。单选题 options 每项填写不同的 label，系统可自动编号，"
        "开放题省略 options。页面自带自由输入。每轮单独调用本工具。"
    )
    input_schema = Clarification.model_json_schema()
    is_external_tool = True
    is_read_only = True
    is_concurrency_safe = False

    async def check_permissions(self, tool_input, context) -> PermissionDecision:
        try:
            Clarification.model_validate(tool_input)
        except ValidationError:
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="请检查问题和选项是否有效、唯一。")
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="等待用户回答。")


def pending_question(state: AgentState, root_job_id: str) -> PendingQuestion | None:
    for call in state.get_awaiting_tool_calls():
        if call.name == AskUser.name and call.state == ToolCallState.SUBMITTED:
            question = Clarification.model_validate_json(call.input)
            return PendingQuestion(
                **question.model_dump(), reply_id=state.reply_id, tool_call_id=call.id, root_job_id=root_job_id,
            )
    return None


def answer_event(question: PendingQuestion, payload: dict) -> ExternalExecutionResultEvent:
    result = ToolResultBlock(
        id=question.tool_call_id,
        name=AskUser.name,
        state=ToolResultState.SUCCESS,
        output=payload["answer"],
        metadata={"question": question.question, "kind": payload["kind"], "value": payload["value"]},
    )
    return ExternalExecutionResultEvent(reply_id=question.reply_id, execution_results=[result])
