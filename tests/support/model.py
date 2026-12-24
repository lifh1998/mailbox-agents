"""脚本模型与工具调用夹具。所有回复均在本地生成。"""

import json
from collections.abc import Callable
from uuid import uuid4

from agentscope.credential import DashScopeCredential
from agentscope.formatter import DashScopeChatFormatter
from agentscope.message import Msg, TextBlock, ToolCallBlock, ToolResultBlock
from agentscope.model import ChatModelBase, ChatResponse, StructuredResponse

from core.features.context.compression import ContextSummary
from core.features.mailbox.tools import ASK_TOOL
from core.features.orchestration.delivery import AnswerCheck, FinalAnswer
from core.features.orchestration.mode import ModeChoice
from core.features.orchestration.plan import PlanDraft, Review, WorkPlanDraft
from core.features.orchestration.react import LeaderPlan


class ScriptedModel(ChatModelBase):
    def __init__(self, respond: Callable[[list[Msg], list[dict]], ChatResponse]) -> None:
        super().__init__(
            credential=DashScopeCredential(api_key="test-key"),
            model="test-model",
            parameters=self.Parameters(),
            stream=False,
        )
        self.formatter = DashScopeChatFormatter()
        self.respond = respond

    async def __call__(self, messages: list[Msg], *, tools: list[dict], **kwargs) -> ChatResponse:
        if len(tools) == 1 and tools[0]["function"]["name"] == "GenerateStructuredOutput":
            # AgentScope 隐去了工具输入的 schema 标题。用互异的字段集选取测试脚本。
            fields = tools[0]["function"]["parameters"]["properties"].keys()
            schemas = (ModeChoice, PlanDraft, WorkPlanDraft, Review, LeaderPlan, AnswerCheck, FinalAnswer, ContextSummary)
            schema, = [candidate for candidate in schemas if candidate.model_fields.keys() == fields]
            response = await self.generate_structured_output(messages, schema)
            return call_tools(tool_call("GenerateStructuredOutput", **response.content))
        return self.respond(messages, tools)

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        """将既有的脚本决策转换为 Leader 的结构化首步。"""
        if structured_model.__name__ == "AnswerCheck":
            return StructuredResponse(content={"action": "publish"})
        if structured_model is ContextSummary:
            return StructuredResponse(content={"summary": "历史资料已归纳。"})
        tools = [{"function": {"name": name}} for name in (ASK_TOOL, "ask_user")]
        response = self.respond(messages, tools)
        calls = [block for block in response.content if isinstance(block, ToolCallBlock)]
        if not calls:
            return StructuredResponse(content={"action": "direct"})
        if calls[0].name == "ask_user":
            return StructuredResponse(content={"action": "clarify", "clarification": json.loads(calls[0].input)})
        assert all(call.name == ASK_TOOL for call in calls)
        return StructuredResponse(content={"action": "delegate", "assignments": [json.loads(c.input) for c in calls]})


def text_response(text: str) -> ChatResponse:
    return ChatResponse(content=[TextBlock(text=text)], is_last=True)


def tool_call(name: str, **arguments) -> ToolCallBlock:
    return ToolCallBlock(id=uuid4().hex, name=name, input=json.dumps(arguments, ensure_ascii=False))


def call_tools(*calls: ToolCallBlock) -> ChatResponse:
    return ChatResponse(content=list(calls), is_last=True)


def _result_text(result: ToolResultBlock) -> str:
    if isinstance(result.output, str):
        return result.output
    return "\n".join(block.text for block in result.output if isinstance(block, TextBlock))
