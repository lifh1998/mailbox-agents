"""交互是一次工具调用的用户输入，结束后原工作继续。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from .jobs import Job, JobConflict

InteractionKind = Literal["approval", "clarification"]
WAITING = {"approval": "waiting_approval", "clarification": "waiting_user_input"}


@dataclass(frozen=True)
class Pause:
    kind: InteractionKind | Literal["assistance"]
    reply_id: str
    tool_call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Interaction:
    job_id: str
    pause: Pause
    status: Literal["pending", "resolved", "cancelled"]
    paused_turn_id: str
    turn_id: str | None
    response: dict | None
    effect_started: bool = False
    effect_committed: bool = False
    effect_output: str | None = None

    def validate_replay(self, reply_id: str, call_id: str | None, payload: dict) -> None:
        if (not self.response or self.pause.reply_id != reply_id
                or (call_id is not None and self.pause.tool_call_id != call_id)
                or any(self.response.get(key) != value for key, value in payload.items())):
            raise JobConflict("该调用或请求标识已用于不同的决定或回答。")


class InteractionReader(Protocol):
    def for_job(self, job_id: str) -> list[Interaction]: ...
    def by_turn(self, turn_id: str) -> Interaction | None: ...


class LocalApprovalStore(Protocol):
    def commit_approval(self, job: Job, expected: Pause, apply: Callable[[], str]) -> str:
        """核对原调用，同一事务内执行同步变更并保存可恢复的简短回执。"""
        ...
