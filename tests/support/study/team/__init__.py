"""角色定义和学习助手的团队装配。"""

from core.team.leader import configure_leader, team_with_leader

from .configuration import STUDY_TEAM, create_study_service

__all__ = ["STUDY_TEAM", "configure_leader", "create_study_service", "team_with_leader"]
