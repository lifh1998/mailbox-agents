"""临时协助 Agent 的只读边界。任何单次工具调用都要通过 SDK 和助手自身的权限检查。"""

from collections.abc import Callable

from agentscope.message import AssistantMsg, TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolResponse
from agentscope.types import ReplyFinishedReason

from core.features.workspace.documents import public_document
from core.features.workspace.results import RESULT_TOOLS

from .tools import AskRequester, RequesterQuestion


class InvalidRequesterQuestion(ValueError):
    """本批调用无法作为协助提问交付。"""


class AssistanceGuard(MiddlewareBase):
    """工具注册时检查静态标注，执行时再检查本次参数和显式授权的附件。"""

    def __init__(self, attachments: list[str], budget: int):
        self._attachments = frozenset(attachments)
        self._remaining = budget
        self.observed = False
        self.question: str | None = None

    async def on_reasoning(self, agent, input_kwargs: dict, next_handler: Callable):
        if self.question is not None:
            # 终结动作已有工具回执，结束本轮，不再调用模型或尝试其他动作。
            yield AssistantMsg(
                name=agent.name, id=agent.state.reply_id, content=[], finished_reason=ReplyFinishedReason.COMPLETED,
            )
            return
        async for event in next_handler(**input_kwargs):
            yield event
        calls = agent.state.get_unfinished_tool_calls(agent.name)
        if any(call.name == AskRequester.name for call in calls):
            # SDK 拆分并发批次之前检查，防止同一轮的其他工具先执行。
            if len(calls) != 1 or type(await agent.toolkit.get_tool(AskRequester.name)) is not AskRequester:
                raise InvalidRequesterQuestion
            try:
                RequesterQuestion.model_validate_json(calls[0].input)
            except ValueError:
                raise InvalidRequesterQuestion from None

    async def on_check_permission(self, agent, input_kwargs: dict, next_handler: Callable) -> PermissionDecision:
        tool = input_kwargs["tool"]
        args = input_kwargs["tool_input"]
        deny = PermissionDecision(behavior=PermissionBehavior.DENY, message="协助仅允许已授权的只读查询。")
        if (tool.is_external_tool or not tool.is_read_only or self._remaining <= 0
                or (tool.name in RESULT_TOOLS and args.get("result_id") not in self._attachments)):
            return deny
        self._remaining -= 1
        if not await tool.check_read_only(args):
            return deny
        # SDK 自动放行只读调用，跳过工具自身的权限判断。标准 FunctionTool 没有
        # 显式策略时依赖调用方白名单，其余工具（包括自定义权限）必须明确放行。
        implicit = (type(tool).check_permissions is FunctionTool.check_permissions
                    and getattr(tool, "_permission", False) is None)
        if not implicit:
            permission = await tool.check_permissions(args, agent.state.permission_context)
            if permission.behavior != PermissionBehavior.ALLOW:
                return deny
        decision = await next_handler(**input_kwargs)
        # 即使工具动态要求 ASK，助手也没有申请人工批准的权限。
        return decision if decision.behavior == PermissionBehavior.ALLOW else deny

    async def on_acting(self, agent, input_kwargs: dict, next_handler: Callable):
        async for event in next_handler(**input_kwargs):
            if isinstance(event, ToolResponse):
                if input_kwargs["tool_call"].name == AskRequester.name:
                    # 提问不计作查询依据，只有普通只读工具才能设置 observed。
                    if event.state == ToolResultState.SUCCESS:
                        self.question = event.content[0].text
                else:
                    event = self._sanitize(event)
            yield event

    def _sanitize(self, response: ToolResponse) -> ToolResponse:
        """不为助手创建快照或转发元数据。过大的查询应缩小范围重查。"""
        if response.state == ToolResultState.INTERRUPTED:
            return response
        if response.state == ToolResultState.SUCCESS and all(isinstance(b, TextBlock) for b in response.content):
            text = "\n".join(block.text for block in response.content).strip()
            if text and len(text) <= 16000:
                self.observed = True
                return ToolResponse(content=[TextBlock(text=public_document(text).text)], state=ToolResultState.SUCCESS)
        return ToolResponse(
            content=[TextBlock(text="本次查询无有效文本或结果过长，请缩小范围。")], state=ToolResultState.ERROR,
        )
