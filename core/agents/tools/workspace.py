"""用一组按角色注册的工具将工作空间连接到 AgentScope。"""

import json
from collections.abc import Callable
from contextvars import ContextVar
from typing import Literal

from agentscope.message import TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolChunk

from core.agents.workspace import (
    APPROVAL_ACTIONS,
    EXECUTE_PYTHON,
    FILE_PREVIEW,
    LIST_FILES,
    PIN_FILE,
    SHARE_FILE,
    WORKSPACE_TOOLS,
    WRITE_FILE,
    Invocation,
    WorkspaceSession,
)
from core.domain.artifacts import ArtifactError, ArtifactQuotaExceeded, ArtifactScope
from core.domain.outcomes import CONFIRMED_FAILURE
from core.ports.sandbox import SandboxError
from core.ports.session import InteractionReader

from .results import describe


class WorkspaceTools(MiddlewareBase):
    """把真实调用 ID 传给工具，隔离并发工具的上下文。权限变更还需核对已受理的决定。"""

    def __init__(self, session: WorkspaceSession, interactions: InteractionReader):
        self.session = session
        self.interactions = interactions
        self._invocation = ContextVar[Invocation]("workspace_invocation")

    async def on_acting(self, agent, input_kwargs: dict, next_handler: Callable):
        call = input_kwargs["tool_call"]
        if call.name not in WORKSPACE_TOOLS:
            async for event in next_handler(**input_kwargs):
                yield event
            return
        token = self._invocation.set(Invocation(agent.state.reply_id, call.id, call.name, call.input))
        try:
            async for event in next_handler(**input_kwargs):
                yield event
        finally:
            self._invocation.reset(token)

    async def on_check_permission(self, agent, input_kwargs: dict, next_handler: Callable) -> PermissionDecision:
        call = input_kwargs["tool_call"]
        if call.name not in APPROVAL_ACTIONS:
            return await next_handler(**input_kwargs)
        try:
            args = json.loads(call.input)
            if not isinstance(args, dict):
                raise ArtifactError("文件操作参数无效。")
            flag = "deliverable" if call.name == SHARE_FILE else "pinned"
            allowed = {"result_id", flag}
            if call.name == SHARE_FILE:
                allowed.add("scope")
            if set(args) - allowed or type(args.get(flag, False)) is not bool:
                raise ArtifactError("无效的文件审批参数。")
            item = self.session.store.retain_owned(self.session.job, args.get("result_id"))
            if call.name == SHARE_FILE:
                scope = ArtifactScope.parse(args.get("scope"))
                audience = {ArtifactScope.USER: "该用户的全部会话", ArtifactScope.SESSION: "本会话的全部角色"}
                if scope not in audience or item.scope.wider_than(scope):
                    raise ArtifactError("共享范围无效。")
                action = "共享给" + audience[scope]
                if args.get("deliverable"):
                    action += "，并作为正式交付长期保留"
            else:
                action = "收藏并保护此文件" if args.get("pinned", True) else "取消收藏，文件今后可能被回收"
            message = f"{item.name}（{item.size_bytes} 字节）\n{item.result_id}\n{action}"
            reply = agent.state.get_reply_message()
            reply.metadata[FILE_PREVIEW] = {"call_id": call.id, "text": message}
        except (ValueError, TypeError):
            return PermissionDecision(behavior=PermissionBehavior.DENY, message="无权管理该文件或请求的范围无效。")
        return await next_handler(**input_kwargs)

    def _approved(self, name: str) -> None:
        job = self.session.job
        call = self._invocation.get()
        item = self.interactions.by_turn(job.turn_id) if job.deciding else None
        if not (item and item.job_id == job.job_id and item.response and item.response.get("approved") is True
                and item.pause.name == name and item.pause.tool_call_id == call.call_id
                and item.pause.reply_id == call.reply_id and item.pause.arguments == call.arguments):
            raise ArtifactError("未获得本次文件操作的有效批准。")

    @staticmethod
    def _failure(exc: Exception) -> ToolChunk:
        category = "workspace_error"
        if isinstance(exc, ArtifactQuotaExceeded):
            category = "quota_exceeded"
        elif isinstance(exc, SandboxError):
            category = "sandbox_error"
        payload = json.dumps({"error": str(exc), "code": category}, ensure_ascii=False)
        return ToolChunk(state=ToolResultState.ERROR, content=[TextBlock(text=payload)],
                         metadata={CONFIRMED_FAILURE: True})

    def build(self, *, analysis_only: bool) -> list[FunctionTool]:
        session = self.session
        allow = PermissionDecision(behavior=PermissionBehavior.ALLOW, message="使用已授权的工作空间。")

        async def list_files(offset: int = 0, limit: int = 12) -> str | ToolChunk:
            """列出当前角色可访问的结果 ID、名称、作用域和用量。每页最多 12 项。"""
            try:
                return json.dumps(session.directory(offset, limit), ensure_ascii=False)
            except ArtifactError as exc:
                return self._failure(exc)

        async def write_file(
            name: str, content: str, scope: Literal["task", "agent"] = "agent",
        ) -> str | ToolChunk:
            """新建文本或 JSON 文件，返回结果 ID。name 只能是文件名，task 仅本任务有效，agent 在本角色跨轮可读。"""
            try:
                item = await session.create(self._invocation.get(), name, content, scope)
                return json.dumps(describe(item), ensure_ascii=False)
            except ArtifactError as exc:
                return self._failure(exc)

        async def execute_python(
            code: str, files: dict[str, str] | None = None, output_name: str = "analysis.json",
            scope: Literal["task", "agent"] = "agent",
        ) -> str | ToolChunk:
            """在独立无状态 Python 环境计算。files 将输入别名映射到可读 result_id。
            用 json.loads(inputs['orders']) 读取文本，print 输出简短结论，emit(value) 一次保存文本或 JSON。
            无宿主目录和网络，不能使用真实路径。文件名由 output_name 指定。
            """
            try:
                result = await session.execute(self._invocation.get(), code, {} if files is None else files, output_name, scope)
                return json.dumps(result, ensure_ascii=False)
            except (ArtifactError, SandboxError) as exc:
                return self._failure(exc)

        async def share_file(
            result_id: str, scope: Literal["session", "user"], deliverable: bool = False,
        ) -> str | ToolChunk:
            """需用户批准。共享自己创建的文件给当前会话或同一用户的所有会话。正式交付时才设 deliverable。"""
            try:
                self._approved(SHARE_FILE)
                item = session.store.share(session.job, result_id, ArtifactScope.parse(scope), deliverable=deliverable)
                return json.dumps(describe(item), ensure_ascii=False)
            except ArtifactError as exc:
                return self._failure(exc)

        async def pin_file(result_id: str, pinned: bool = True) -> str | ToolChunk:
            """需用户批准。收藏或取消收藏自己创建的文件。收藏后不会自动清理。"""
            try:
                self._approved(PIN_FILE)
                item = session.store.pin(session.job, result_id, pinned)
                return json.dumps(describe(item), ensure_ascii=False)
            except ArtifactError as exc:
                return self._failure(exc)

        tools = [FunctionTool(list_files, name=LIST_FILES, is_read_only=True, permission=allow)]
        if session.policy.sandbox is not None:
            tools.append(FunctionTool(execute_python, name=EXECUTE_PYTHON, permission=allow, is_concurrency_safe=False))
        if not analysis_only:
            tools.append(FunctionTool(write_file, name=WRITE_FILE, permission=allow, is_concurrency_safe=False))
            for name, function in ((SHARE_FILE, share_file), (PIN_FILE, pin_file)):
                decision = PermissionDecision(behavior=PermissionBehavior.ASK, message=APPROVAL_ACTIONS[name])
                tools.append(FunctionTool(function, name=name, permission=decision, is_concurrency_safe=False))
        return tools
