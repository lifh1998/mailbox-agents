"""交互是一次工具调用的用户输入，结束后原工作继续。"""

from dataclasses import dataclass
from typing import Literal

from .jobs import JobConflict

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
