"""角色配置契约。团队策略创建配置，运行器按配置执行。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatModelBase
from agentscope.state import AgentState
from agentscope.tool import Toolkit

from core.features.assistance.models import CommunicationPolicy
from core.features.workspace.service import Workspace

if TYPE_CHECKING:
    from core.features.mailbox.tools import MemberMailbox
    from core.features.memory.service import MemorySession


@dataclass(frozen=True)
class AgentConfiguration:
    """业务为一个执行项提供的角色和运行配置。"""

    name: str
    system_prompt: str
    model: ChatModelBase
    toolkit: Toolkit
    stream_answer: bool = False
    approval_tools: frozenset[str] = frozenset()
    approval_effect_tools: frozenset[str] = frozenset()
    mailbox: "MemberMailbox | None" = None
    required_mail: set[str] = field(default_factory=set)
    approval_descriptions: dict[str, str] = field(default_factory=dict)
    middlewares: tuple[MiddlewareBase, ...] = ()
    # 推理和工具已结束。交付检查在事务外完成，不得重放本轮工具。
    finalize: Callable[[AgentState], Awaitable[None]] | None = None
    # 只允许在结算事务内同步提交本轮已准备好的变更。
    commit: Callable[[], None] | None = None
    allow_compression_tool: bool = False
    workspace: Workspace | None = None
    memory: "MemorySession | None" = None
    communication: CommunicationPolicy = CommunicationPolicy()

    @property
    def required_delivery_key(self) -> str | None:
        return self.mailbox.delivery_key if self.mailbox else None

    async def serialize_approvals(self) -> None:
        """同一次推理可以产生多个调用，但需要人工确认的工具必须逐个进入权限检查。"""
        for name in self.approval_tools:
            tool = await self.toolkit.get_tool(name)
            if tool and tool.is_concurrency_safe:
                tool.is_concurrency_safe = False
