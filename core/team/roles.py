"""团队名册和持久化角色会话之间的映射。"""

from dataclasses import dataclass
from pathlib import Path

import frontmatter

from core.domain.identity import member_key
from core.domain.jobs import Job


@dataclass(frozen=True)
class AgentRole:
    role_id: str
    name: str
    prompt_path: Path
    shared_tool_names: tuple[str, ...] = ()

    def load_prompt(self) -> str:
        prompt = self._load_profile().content.strip()
        if not prompt:
            raise ValueError(f"角色 {self.role_id} 的系统提示词为空。")
        return prompt

    def load_description(self) -> str:
        description = self._load_profile().get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"角色 {self.role_id} 的 Markdown 缺少 description。")
        return description.strip()

    def _load_profile(self) -> frontmatter.Post:
        return frontmatter.loads(self.prompt_path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class AgentTeam:
    entry_role: str
    roles: tuple[AgentRole, ...]

    @property
    def entry(self) -> AgentRole:
        return next(role for role in self.roles if role.role_id == self.entry_role)

    @property
    def members(self) -> tuple[AgentRole, ...]:
        return tuple(role for role in self.roles if role.role_id != self.entry_role)

    def role_for(self, job: Job) -> AgentRole:
        if job.actor_session_key == job.conversation_id:
            return self.entry
        # 兼容按角色名构造的历史专家会话键。
        for role in self.members:
            if member_key(job.conversation_id, role.name) == job.actor_session_key:
                return role
        raise ValueError(f"未知执行角色：{job.actor_session_key}")
