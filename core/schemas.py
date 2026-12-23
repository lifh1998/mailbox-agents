"""会话、任务和交互的共享数据契约，供内核、服务及传输层使用。"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from core.domain.identity import DEFAULT_USER_ID, AnswerText, Identifier
from core.domain.tracing import Attribute

MESSAGE_LIMIT = 40


class ChoiceDraft(BaseModel):
    id: Identifier | None = Field(default=None, description="可省略，系统将按顺序编号")
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class Choice(ChoiceDraft):
    id: Identifier = Field(...)


class Clarification(BaseModel):
    question: AnswerText
    options: list[Choice] = Field(
        default_factory=list, max_length=6,
        description="开放题省略，单选题每项填写不同的 label。页面自带自由输入。",
    )

    @field_validator("options", mode="before", json_schema_input_type=list[ChoiceDraft] | None)
    @classmethod
    def normalize_options(cls, options):
        # 开放题允许没有选项。按原序生成稳定编号，刷新或恢复时仍能匹配原答案。
        if options is None:
            return []
        if not isinstance(options, list):
            return options
        return [
            {**item, "id": f"option-{index}"} if isinstance(item, dict) and item.get("id") is None else item
            for index, item in enumerate(options, 1)
        ]

    @model_validator(mode="after")
    def distinct_choices(self) -> "Clarification":
        if (len({option.id for option in self.options}) != len(self.options)
                or len({option.label for option in self.options}) != len(self.options)):
            raise ValueError("候选项的编号和名称必须分别唯一。")
        return self


class PendingQuestion(Clarification):
    reply_id: str
    tool_call_id: str
    root_job_id: str


class Answer(BaseModel):
    reply_id: Identifier
    tool_call_id: Identifier
    kind: Literal["choice", "text"]
    value: AnswerText
    request_id: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None


class ApprovalCopy(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]


Mode = Literal["react", "plan", "auto"]


class Question(BaseModel):
    """提问请求体；在入口处做长度校验，避免超长输入进入 LLM。"""

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
    mode: Mode = "react"
    request_id: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None


class Decision(BaseModel):
    """同一回复可多次暂停。旧客户端只允许在首个审批省略调用标识。"""

    reply_id: Identifier
    tool_call_id: Identifier | None = None
    approved: bool
    request_id: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None


class TurnAccepted(BaseModel):
    """POST 受理回执（202）：轮次已交给后台任务执行，
    进度通过 SSE（/stream）推送，客户端不再等待整轮结果。"""

    user_id: str = DEFAULT_USER_ID
    session_id: str
    turn_id: str
    job_id: str
    root_job_id: str


class AssistanceView(BaseModel):
    """一次内部协助的公开进度，不携带请求参数、回执正文和临时角色地址。"""

    requester_job_id: str
    requester: str
    helper: str
    step_id: str | None = None
    assignment_no: int | None = None
    status: Literal["queued", "running", "cancelling", "cancelled", "completed", "blocked", "failed", "need_information"]
    reused: bool = False


class JobView(BaseModel):
    job_id: str
    root_job_id: str
    status: str
    kind: str
    attempts: int
    last_error: str | None = None
    question: str | None = None
    actor_session_key: str | None = None
    delegated: bool = False
    requested_mode: Mode = "react"
    mode: Mode = "react"
    plan: dict | None = None
    assistance: list[AssistanceView] = Field(default_factory=list)
    children: list["JobView"] = Field(default_factory=list)


class ExecutionEvent(BaseModel):
    seq: int
    job_id: str
    timestamp: float
    actor: str
    step_id: str | None = None
    kind: str
    name: str | None = None
    content: str
    trace_id: str | None = None
    span_id: str | None = None
    parent_span_id: str | None = None
    links: list[str] = Field(default_factory=list)
    turn_id: str | None = None
    attempt: int | None = None
    recorded_at: float | None = None
    duration_ms: float | None = None
    status: str | None = None
    attributes: dict[str, Attribute] = Field(default_factory=dict)


class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "member"]
    text: str
    actor: str | None = None
    letter_id: str | None = None
    root_job_id: str | None = None
    answer_text: str | None = None
    seq: int | None = None


class MessagePage(BaseModel):
    """消息按时间正序排列。下一页排除当前页最早的序号。"""

    messages: list[ChatMessage]
    next_before: int | None = None
    message_jobs: list[JobView] = Field(default_factory=list)


class PendingApproval(BaseModel):
    """审批预览。plans 是原有 HTTP 与 SSE 字段名。"""

    reply_id: str
    tool_call_id: str
    plans: list[str]
    title: str = "确认执行这项操作？"
    summary: str = "同意后将按下方内容执行，拒绝将跳过本次操作。"
    root_job_id: str | None = None


class SessionView(MessagePage):
    """会话状态与消息窗口。脚本默认读取完整消息，网页按需加载早期消息。"""

    user_id: str = DEFAULT_USER_ID
    session_id: str
    pending: PendingApproval | None = None
    clarification: PendingQuestion | None = None
    trace: list[str] = Field(default_factory=list)
    # active 只反映入口角色的执行情况。
    active: bool = False
    turn_id: str | None = None
    # 有未结束的根任务时禁止新问题，原任务的审批、回答和停止仍可用。
    busy: bool = False
    working: list[str] = Field(default_factory=list)
    jobs: list[JobView] = Field(default_factory=list)
