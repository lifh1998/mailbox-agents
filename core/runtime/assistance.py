"""临时只读协助的执行边界。每次领取构造空白状态，不加载目标专家的聊天与工作资料。"""

import asyncio
from contextlib import aclosing
from time import time

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.event import RequireExternalExecutionEvent, RequireUserConfirmEvent
from agentscope.message import Msg, UserMsg
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason

from core.contracts.jobs import Job
from core.contracts.redaction import public_text
from core.features.assistance.guard import AssistanceGuard, InvalidRequesterQuestion
from core.features.assistance.models import AssistanceResult
from core.features.assistance.tools import AskRequester
from core.features.workspace.models import attachment_note
from core.sdk.state import tag_reply

from .configuration import AgentConfiguration
from .events import TurnEvents


async def run_assistance(
    job: Job, state: AgentState, config: AgentConfiguration, output: TurnEvents,
) -> AssistanceResult:
    policy = config.communication
    payload = job.payload
    if not policy.permits(payload["requester_role_id"], payload["target_role_id"]):
        return AssistanceResult(status="blocked", content="当前策略未开放该协助路由。")
    remaining = min(policy.timeout_seconds, payload["deadline"] - time())
    if remaining <= 0:
        return AssistanceResult(status="failed", content="协助已超时。")
    try:
        async with asyncio.timeout(remaining):
            available = await config.toolkit.get_tool_schemas()
            if not any(schema["function"]["name"] != AskRequester.name for schema in available):
                return AssistanceResult(status="blocked", content="没有获准的只读工具或附件。")
            attachments = payload.get("attachments", [])
            question = UserMsg("user", payload["objective"] + attachment_note(attachments))
            guard = AssistanceGuard(attachments, policy.max_iterations)
            agent = Agent(
                name=config.name, system_prompt=config.system_prompt, model=config.model, state=state,
                toolkit=config.toolkit, middlewares=[output.tools, guard],
                injection_config=InjectionConfig(inject_runtime_state=False),
                context_config=ContextConfig(compression_tool_enabled=False),
                react_config=ReActConfig(max_iters=policy.max_iterations, interruption_raise_cancelled_error=True),
            )
            text = ""
            async with aclosing(agent.reply_stream(question, yield_final_msg=True)) as events:
                async for event in events:
                    if isinstance(event, (RequireUserConfirmEvent, RequireExternalExecutionEvent)):
                        return AssistanceResult(status="blocked", content="协助不允许发起进一步交互。")
                    if isinstance(event, Msg) and event.finished_reason == ReplyFinishedReason.COMPLETED:
                        text = event.get_text_content().strip()
                    else:
                        await output.observe(event, config, state)
            tag_reply(state, job)
            if guard.question is not None:
                return AssistanceResult(status="need_information", content=guard.question)
            if not guard.observed or not text:
                return AssistanceResult(status="blocked", content="未取得可交付的只读查询依据。")
            if len(text) > 4000:
                return AssistanceResult(status="blocked", content="协助结论过长，请缩小查询目标。")
            return AssistanceResult(status="completed", content=public_text(text))
    except InvalidRequesterQuestion:
        return AssistanceResult(status="blocked", content="协助提问必须单独调用，且仅包含一个有效问题。")
    except TimeoutError:
        return AssistanceResult(status="failed", content="协助已超时。")
