"""团队结构与内置角色。"""

from core.agents.model_calls import StatelessAgent
from core.domain.outcomes import Finding, Observation, Target

from .app import RunningTeam, TeamApp, create_team_service
from .execution import TeamExecution
from .leader import configure_leader, team_with_leader
from .member import MemberRegistration, member_prompt
from .roles import AgentRole, AgentTeam

__all__ = [
    "AgentRole", "AgentTeam", "TeamExecution", "MemberRegistration", "Finding", "Observation", "Target", "StatelessAgent",
    "configure_leader", "member_prompt", "team_with_leader",
    "RunningTeam", "TeamApp", "create_team_service",
]
