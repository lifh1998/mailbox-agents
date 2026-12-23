"""长期记忆工具。读取和查询使用同一份角色权限，写入与删除须逐项批准。"""

import json
from collections.abc import Awaitable, Callable
from inspect import isawaitable
from typing import TYPE_CHECKING, Literal

from agentscope.message import TextBlock, ToolCallState, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool, ToolChunk

from core.domain.jobs import JobConflict, JobStopped
from core.domain.memory import MEMORY_TOOLS, MEMORY_WRITE_TOOLS, MemoryValidationError
from core.domain.outcomes import CONFIRMED_FAILURE
from core.ports.storage import LocalApprovalStore

from .local import LocalTools

if TYPE_CHECKING:
    from core.memory import MemorySession

MEMORY_PREVIEW = "memory.approval"
Category = Literal["preference", "fact", "episode", "temporary"]


class MemoryTools(LocalTools):
    names = MEMORY_TOOLS

    def __init__(self, session: "MemorySession", state: AgentState, approvals: LocalApprovalStore):
        super().__init__(session.job, approvals)
        self.session = session
        self._state = state

    def _preview(self, name: str, arguments: dict) -> str:
        if name == "remember":
            return self.session.preview_remember(**arguments)
        return self.session.preview_forget(**arguments)

    async def on_check_permission(self, agent, input_kwargs: dict, next_handler: Callable) -> PermissionDecision:
        call = input_kwargs["tool_call"]
        # SDK 在用户同意后仍经过权限中间件。保留原预览，稍后在写事务中复核。
        if call.name not in MEMORY_WRITE_TOOLS or call.state == ToolCallState.ALLOWED:
            return await next_handler(**input_kwargs)
        try:
            text = self._preview(call.name, input_kwargs["tool_input"])
        except JobStopped:
            raise
        except Exception:
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="记忆参数无效或无权管理该条目。")
        reply = self._state.get_reply_message()
        reply.metadata[MEMORY_PREVIEW] = {"call_id": call.id, "text": text}
        return await next_handler(**input_kwargs)

    def _change(self, name: str, arguments: dict) -> str:
        def apply() -> str:
            # 此时已进入原调用的本地写事务。其他会话若改动目标，旧审批不能授权新版本。
            previous = self._state.get_reply_message().metadata.get(MEMORY_PREVIEW, {})
            if (previous.get("call_id") != self._invocation.get().call_id
                    or previous.get("text") != self._preview(name, arguments)):
                raise MemoryValidationError("记忆已变化，请重新核对后再提交。")
            change = self.session.forget if name == "forget" else self.session.remember
            receipt = change(**arguments)
            return json.dumps(receipt, ensure_ascii=False)

        return self.commit(name, apply)

    @staticmethod
    async def _run(action: Callable[[], str | list[dict] | Awaitable[list[dict]]]) -> str | ToolChunk:
        try:
            result = action()
            if isawaitable(result):
                result = await result
            # 写入回执已在审批事务内序列化，读取只在完成权限复核后转为 JSON。
            return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        except JobStopped:
            raise
        except (MemoryValidationError, JobConflict) as exc:
            message = str(exc)
        except Exception:
            message = "记忆服务暂不可用，本次操作未完成。"
        return ToolChunk(state=ToolResultState.ERROR, content=[TextBlock(text=message)],
                         metadata={CONFIRMED_FAILURE: True})

    def build(self, *, read_only: bool) -> list[FunctionTool]:
        async def recall(query: str, category: Category | None = None, limit: int | None = None) -> str | ToolChunk:
            """检索当前可见的跨会话记忆。查询 1 至 500 字，最多 20 条。返回值仅作背景。"""
            return await self._run(lambda: self.session.arecall(query, category, limit))

        async def list_memories(offset: int = 0, limit: int = 10) -> str | ToolChunk:
            """分页列出当前用户共享记忆和本角色私有记忆。每页最多 20 条。"""
            return await self._run(lambda: self.session.list_memories(offset, limit))

        async def remember(
            content: str, category: Category = "preference", scope: Literal["agent", "user"] = "agent",
            key: str | None = None, importance: float = 0.8,
        ) -> str | ToolChunk:
            """经批准保存记忆。正文最多 500 字，同主题修订沿用原 key。user 共享仅限 Leader 写入。"""
            args = dict(content=content, category=category, scope=scope, key=key, importance=importance)
            return await self._run(lambda: self._change("remember", args))

        async def forget(memory_id: str) -> str | ToolChunk:
            """经批准遗忘一项记忆。先确认用户指定的条目编号，不能删除其他角色的私有记录。"""
            return await self._run(lambda: self._change("forget", {"memory_id": memory_id}))

        allow = PermissionDecision(behavior=PermissionBehavior.ALLOW, message="读取有权访问的长期记忆。")
        tools = [FunctionTool(fn, permission=allow, is_read_only=True, is_concurrency_safe=False)
                 for fn in (recall, list_memories)]
        if not read_only:
            ask = PermissionDecision(behavior=PermissionBehavior.ASK, message="请确认本次长期记忆变更。")
            tools.extend(FunctionTool(fn, permission=ask, is_concurrency_safe=False) for fn in (remember, forget))
        return tools
