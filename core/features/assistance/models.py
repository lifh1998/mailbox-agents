"""团队通信权限和局部协助的值对象。策略不依赖执行模式和业务名称。"""

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator, model_validator

from core.contracts.identity import AnswerText, Identifier
from core.features.workspace.models import MAX_ATTACHMENTS, AttachmentId, validate_attachments

ASSIST_TOOL = "request_assistance"
ASK_REQUESTER_TOOL = "ask_requester"


class StepAssistance(BaseModel):
    """单个计划步骤的只读授权上限。使用角色 ID，避免改名后改变权限。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: StrictBool = False
    allowed_agents: tuple[Identifier, ...] = Field(
        default=(), description="本步骤可请求只读补查的目标角色 ID，必须来自 Leader 提供的允许方向。",
    )

    @model_validator(mode="after")
    def check_targets(self):
        if self.enabled != bool(self.allowed_agents):
            raise ValueError("启用协助时必须指定目标角色，关闭时目标列表须为空。")
        if len(set(self.allowed_agents)) != len(self.allowed_agents):
            raise ValueError("协助目标不能重复。")
        return self


class CommunicationMode(StrEnum):
    CENTRALIZED = "centralized"
    CONTROLLED = "controlled"


@dataclass(frozen=True)
class CommunicationPolicy:
    mode: CommunicationMode | str = CommunicationMode.CENTRALIZED
    routes: Mapping[str, Iterable[str]] = field(default_factory=dict)
    max_depth: int = 1
    max_requests: int = 8
    timeout_seconds: float = 60.0
    max_iterations: int = 6

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", CommunicationMode(self.mode))
        if type(self.max_depth) is not int or self.max_depth != 1:
            raise ValueError("仅支持一层专家协助。")
        for limit in (self.max_requests, self.max_iterations):
            if type(limit) is not int or not 1 <= limit <= 100:
                raise ValueError("协助预算和迭代次数须为 1 到 100 之间的整数。")
        seconds = self.timeout_seconds
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("协助时限必须为有限正数。")
        if not isinstance(self.routes, Mapping):
            raise ValueError("需要按角色 ID 配置协助路由。")
        routes = {}
        for source, targets in self.routes.items():
            if isinstance(targets, str) or not isinstance(targets, Iterable):
                raise ValueError("请以列表形式提供协助对象。")
            names = tuple(targets)
            if any(not isinstance(n, str) or not n.strip() or n != n.strip() or n == "leader"
                   for n in (source, *names)) or source in names:
                raise ValueError("协助仅允许不同的专家角色 ID。")
            routes[source] = frozenset(names)
        object.__setattr__(self, "routes", MappingProxyType(routes))

    def validate_roles(self, role_ids: Iterable[str]) -> None:
        known = set(role_ids)
        if any(k not in known or not set(v) <= known for k, v in self.routes.items()):
            raise ValueError("协助路由引用了未注册的专家角色 ID。")

    def targets_for(self, role_id: str) -> frozenset[str]:
        if self.mode != CommunicationMode.CONTROLLED:
            return frozenset()
        return frozenset(self.routes.get(role_id, ()))

    def permits(self, sender: str, target: str) -> bool:
        return target in self.targets_for(sender)

    def restricted(self, sender: str, allowed_agents: Iterable[str]) -> "CommunicationPolicy":
        """只保留本次申请方拥有且步骤允许的方向，沿用团队的限额、时限和深度。"""
        return replace(self, routes={sender: self.targets_for(sender).intersection(allowed_agents)})


class AssistanceRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    agent: Identifier
    objective: AnswerText
    attachments: list[AttachmentId] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)

    @field_validator("attachments")
    @classmethod
    def check_ids(cls, values: list[str]) -> list[str]:
        return validate_attachments(values)

    def fingerprint(self) -> str:
        fields = (self.agent, " ".join(self.objective.split()), sorted(self.attachments))
        return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


class AssistanceResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    status: Literal["completed", "blocked", "failed", "need_information"]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


def would_cycle(sender: str, target: str, edges: Iterable[tuple[str, str]]) -> bool:
    """等待边从申请者指向依赖。增加边前只需判断目标能否走回申请者。"""
    graph: dict[str, set[str]] = {}
    for source, dependency in edges:
        graph.setdefault(source, set()).add(dependency)
    frontier = [target]
    visited = set()
    while frontier:
        node = frontier.pop()
        if node == sender:
            return True
        if node not in visited:
            visited.add(node)
            frontier.extend(graph.get(node, ()))
    return False
