"""团队执行框架。角色与执行策略按需加载，独立于应用服务和部署环境。"""

from typing import TYPE_CHECKING

from core.features.assistance.models import CommunicationMode, CommunicationPolicy
from core.features.memory.models import Memory

if TYPE_CHECKING:
    from core.features.mailbox.operations import Operation
    from core.features.workspace.service import Workspace
    from core.runtime.snapshots import ApprovalPreview
    from core.team.assembly import AgentScopeSessionManager

    from .team import (
        AgentRole,
        Finding,
        MemberRegistration,
        Observation,
        RunningTeam,
        StatelessAgent,
        Target,
        TeamApp,
        TeamExecution,
        create_team_service,
    )

__all__ = [
    "Workspace", "Memory", "CommunicationMode", "CommunicationPolicy",
    "AgentRole", "MemberRegistration", "TeamExecution", "StatelessAgent", "Finding", "Observation", "Target",
    "TeamApp", "RunningTeam", "Operation", "create_team_service", "AgentScopeSessionManager", "ApprovalPreview",
]


def __getattr__(name: str):
    if name == "Workspace":
        from core.features.workspace.service import Workspace
        return Workspace
    if name == "Operation":
        from core.features.mailbox.operations import Operation
        return Operation
    if name == "AgentScopeSessionManager":
        from core.team.assembly import AgentScopeSessionManager
        return AgentScopeSessionManager
    if name == "ApprovalPreview":
        from core.runtime.snapshots import ApprovalPreview
        return ApprovalPreview
    if name in __all__:
        from . import team
        return getattr(team, name)
    raise AttributeError(name)
