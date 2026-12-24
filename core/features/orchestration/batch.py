"""专家已接受明确操作列表时，按执行回执推进，一次只向 SDK 提交一个调用。"""

import json

from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse

from core.contracts.jobs import Job
from core.features.mailbox.operations import OperationBatch
from core.sdk.state import JOB_METADATA


class BatchRouting(MiddlewareBase):
    """不自行调用业务工具。每项都经过 AgentScope 的权限检查、暂停和实际执行。"""

    def __init__(self, job: Job, batch: OperationBatch):
        self.job = job
        self.batch = batch

    async def on_model_call(self, agent, input_kwargs, next_handler):
        finished = {
            (b.id, b.name) for msg in agent.state.context
            if msg.metadata.get(JOB_METADATA) == self.job.job_id
            for b in msg.content if isinstance(b, ToolResultBlock)
        }
        for item in self.batch.items:
            action = item.operation
            if (item.call_id, action.name) not in finished:
                return self._call(item.call_id, action.name, action.arguments)
        return ChatResponse(content=[TextBlock(text="按本次各项调用的回执交付。")], is_last=True)

    @staticmethod
    def _call(call_id: str, name: str, args: dict) -> ChatResponse:
        call = ToolCallBlock(id=call_id, name=name, input=json.dumps(args, ensure_ascii=False))
        return ChatResponse(content=[call], is_last=True)
