"""本地工具共用的 SDK 调用标识与事务边界。"""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from agentscope.middleware import MiddlewareBase

from core.domain.interactions import Pause
from core.domain.jobs import Job, JobConflict
from core.ports.storage import LocalApprovalStore
from core.ports.work import run_storage


@dataclass(frozen=True)
class Invocation:
    reply_id: str
    call_id: str
    tool: str
    arguments: str


class LocalTools(MiddlewareBase):
    """按实际调用绑定权限。模型不能指定执行身份或代替另一个调用提交变更。"""

    names: frozenset[str]

    def __init__(self, job: Job, approvals: LocalApprovalStore):
        self._job = job
        self._approvals = approvals
        self._invocation = ContextVar[Invocation]("local_invocation")

    async def on_acting(self, agent, input_kwargs: dict, next_handler: Callable):
        call = input_kwargs["tool_call"]
        if call.name not in self.names:
            async for event in next_handler(**input_kwargs):
                yield event
            return
        token = self._invocation.set(Invocation(agent.state.reply_id, call.id, call.name, call.input))
        try:
            async for event in next_handler(**input_kwargs):
                yield event
        finally:
            self._invocation.reset(token)

    async def commit(self, name: str, apply: Callable[[], str]) -> str:
        call = self._invocation.get(None)
        if call is None or call.tool != name:
            raise JobConflict("未找到对应的工具调用。")
        expected = Pause("approval", call.reply_id, call.call_id, name, call.arguments)
        return await run_storage(self._approvals, self._approvals.commit_approval, self._job, expected, apply)
