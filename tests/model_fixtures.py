"""为回归测试提供确定性的模型回复和工具调用。"""

import json
import re
from collections.abc import Callable
from uuid import uuid4

from agentscope.credential import DashScopeCredential
from agentscope.formatter import DashScopeChatFormatter
from agentscope.message import HintBlock, Msg, TextBlock, ToolCallBlock, ToolResultBlock
from agentscope.model import ChatModelBase, ChatResponse, StructuredResponse

from core.agents.context.compression import ContextSummary
from core.agents.mailbox import ASK_TOOL, REPORT_TOOL, letter_text
from core.team.strategies.delivery import AnswerCheck, FinalAnswer
from core.team.strategies.mode import ModeChoice
from core.team.strategies.plan import PlanDraft, Review, WorkPlanDraft
from core.team.strategies.react import LeaderPlan
from tests.support.study.team.agents import concept_agent, exercise_agent, plan_agent
from tests.support.study.tools import RECALL_TOOL, SAVE_TOOL

EXERCISE_TOOL_NAME = "mcp__study__get_venv_exercise"
PLAN_MEMBER = plan_agent.ROLE.name
PLAN_HANDOFF = "保存审批\n"


def delegate_plan(plan: str) -> ChatResponse:
    return call_tools(tool_call(ASK_TOOL, to=PLAN_MEMBER, brief=PLAN_HANDOFF + plan))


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


def study_response(messages: list[Msg], tools: list[dict]) -> ChatResponse:
    if not tools:
        return text_response('{"title":"保存计划？","summary":"将计划写入当前会话。"}')
    available = {schema["function"]["name"] for schema in tools}
    user_index = next((index for index in reversed(range(len(messages))) if messages[index].role == "user"), None)
    request = messages[user_index].get_text_content() if user_index is not None else ""
    turn = messages[user_index + 1:] if user_index is not None else messages
    results = {block.name: block for msg in turn for block in msg.content if isinstance(block, ToolResultBlock)}
    letters = {
        block.source: letter_text(block) for msg in turn for block in msg.content
        if isinstance(block, HintBlock) and block.source
    }

    if REPORT_TOOL in available:
        return _member_response(available, results, "\n".join(letters.values()))

    members = (concept_agent.ROLE.name, exercise_agent.ROLE.name)
    if SAVE_TOOL in results:
        return text_response("审批已处理。")
    if PLAN_MEMBER in letters:
        return text_response("审批已处理。" if "查询" not in request else letters[PLAN_MEMBER])
    if "查询" in request and "计划" in request and ASK_TOOL not in results:
        return call_tools(tool_call(ASK_TOOL, to=PLAN_MEMBER, brief="查询已批准计划"))
    if all(name in letters for name in members):
        if any(isinstance(block, ToolCallBlock) and block.name == ASK_TOOL
               and json.loads(block.input).get("to") == PLAN_MEMBER for msg in turn for block in msg.content):
            return text_response("等审批结果。")
        return delegate_plan("\n".join(letters[name] for name in members))
    if any(name in letters for name in members) or ASK_TOOL in results:
        return text_response("等成员回信。")
    if "计划" in request:
        match = re.search(r"(\d+)\s*分钟", request)
        minutes = int(match[1]) if match else 15
        return call_tools(
            tool_call(ASK_TOOL, to=members[0], brief="讲解虚拟环境。"),
            tool_call(ASK_TOOL, to=members[1], brief=f"设计 {minutes} 分钟的练习。"),
        )
    return text_response("运行 python -m venv .venv 创建虚拟环境。")


def _member_response(available: set[str], results: dict[str, ToolResultBlock], letter: str) -> ChatResponse:
    if REPORT_TOOL in results:
        return text_response("已汇报。")
    if SAVE_TOOL in available:
        for name in (SAVE_TOOL, RECALL_TOOL):
            if name in results:
                return call_tools(tool_call(REPORT_TOOL, content=_result_text(results[name])))
        if PLAN_HANDOFF in letter:
            draft = letter.split(PLAN_HANDOFF, 1)[1].split("\n（完成后用", 1)[0]
            return call_tools(tool_call(SAVE_TOOL, plan=draft))
        return call_tools(tool_call(RECALL_TOOL))
    if EXERCISE_TOOL_NAME in available:
        if EXERCISE_TOOL_NAME in results:
            return call_tools(tool_call(REPORT_TOOL, content=_result_text(results[EXERCISE_TOOL_NAME])))
        minutes = re.search(r"(\d+)\s*分钟", letter)
        assert minutes is not None, letter
        return call_tools(tool_call(EXERCISE_TOOL_NAME, minutes=int(minutes[1])))
    if "Skill" not in results:
        return call_tools(tool_call("Skill", skill="study-plan"))
    assert "验收目标" in _result_text(results["Skill"])
    return call_tools(tool_call(REPORT_TOOL, content="说明虚拟环境如何隔离项目依赖。"))
