"""存储只识别检查点归属和公开投影。消息格式及其恢复语义由执行框架提供。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal, Protocol, TypeVar

from .interactions import InteractionKind, Pause
from .jobs import Job
from .sessions import ChatMessage
from .tracing import TraceOptions


class Checkpoint(Protocol):
    @property
    def session_id(self) -> str: ...
    @property
    def reply_id(self) -> str | None: ...


class Letter(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def source(self) -> str | None: ...


class LetterCodec(Protocol):
    """信件 JSON 中的 id 和 source 供投递关联和事件查询使用。"""

    def encode_letter(self, source: str, hint: str) -> str: ...
    def decode_letter(self, data: str) -> Letter: ...
    def letter_text(self, data: str) -> str: ...


@dataclass(frozen=True)
class MessageDelta:
    """从 start 重新投影。存储先查询已确认的回信，再按原上下文位置写入公开消息。"""

    start: int
    sealed: int
    anchor: str
    hint_ids: list[str]
    messages: Callable[[set[str]], Iterable[tuple[int, ChatMessage]]]


State = TypeVar("State", bound=Checkpoint)
TraceEvent = tuple[str, str, TraceOptions]


class CheckpointCodec(Protocol[State]):
    def empty(self, session_id: str) -> State: ...
    def encode(self, state: State) -> str: ...
    def decode(
        self, data: str, session_id: str, *, author: Callable[[str], str] | None = None,
    ) -> State: ...
    def pending(self, state: State) -> State | None: ...
    def retained_memory(self, state: State) -> State | None: ...
    def interrupt_pending(self, state: State, owner: Job) -> bool: ...
    def read_pause(self, state: State, kind: InteractionKind | Literal["assistance"]) -> Pause: ...
    def has_delivery_draft(self, state: State, job: Job) -> bool: ...
    def message_delta(self, state: State, count: int | None, anchor: str | None) -> MessageDelta: ...
    def events(self, state: State, root_id: str) -> Iterable[TraceEvent]: ...
    def answers(self, state: State, root_id: str | None) -> dict[str, tuple[str, str]]: ...


class Checkpoints(CheckpointCodec[State], LetterCodec, Protocol[State]):
    """同一驱动使用配套的检查点与信件格式。"""


class StateReader(Protocol):
    def load(self, session_id: str) -> Checkpoint: ...
