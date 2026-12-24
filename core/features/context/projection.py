"""跨任务共享的对话投影。保留已结束对话的问答，隔离执行中的指令和内部过程。"""

from collections.abc import Iterable
from dataclasses import dataclass

from agentscope.message import (
    AssistantMsg,
    HintBlock,
    Msg,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
    UserMsg,
)
from agentscope.state import AgentState

from core.contracts.jobs import Job
from core.features.interaction.ask_user import AskUser
from core.features.mailbox.ports import MailboxStore
from core.sdk.state import DIALOGUE_THROUGH, ROOT_METADATA

RECENT_TURNS = 3
_WORK = "team.work"


def completed_dialogue(store: MailboxStore, job: Job, messages: Iterable[Msg]) -> list[tuple[Msg, Msg]]:
    """只让已成功结算且有回复的问题进入下一轮，过滤中间分工和工具数据。"""
    if job.is_member:
        return [
            (UserMsg("user", "【Leader 历史分工】" + request.hint, id=request.id),
             AssistantMsg(job.member_name, "【历史回信】" + reply.hint, id=reply.id))
            for request, reply in store.member_dialogue(job)
            if isinstance(request.hint, str) and isinstance(reply.hint, str)
        ]
    if job.kind not in {"message", "answer", "inbox", "summary"} or job.actor_session_key != job.conversation_id:
        return []
    completed = {
        root.job_id for root in store.session_jobs(job.conversation_id, roots=True)
        if root.status == "succeeded" and root.job_id != job.root_job_id
    }
    questions: dict[str, Msg] = {}
    answers: dict[str, Msg] = {}
    clarifications: dict[str, list[TextBlock]] = {}
    for message in messages:
        root = message.metadata.get(ROOT_METADATA)
        if root not in completed or message.role not in {"user", "assistant"}:
            continue
        for block in message.content:
            if (isinstance(block, ToolResultBlock) and block.name == AskUser.name
                    and block.state == ToolResultState.SUCCESS and isinstance(block.output, str)):
                detail = f"\n补充问题 {block.metadata.get('question', '')}\n用户回答 {block.output}"
                clarifications.setdefault(root, []).append(TextBlock(text=detail))
        blocks = [b for b in message.content if isinstance(b, TextBlock) and b.text.strip()]
        if not blocks:
            continue
        target = questions if message.role == "user" else answers
        target[root] = message.model_copy(update={"content": blocks})

    for root, details in clarifications.items():
        if root in questions:
            questions[root].content.extend(details)
    return [(question, answers[root]) for root, question in questions.items() if root in answers]


@dataclass
class Dialogue:
    """游标只在生成摘要后前移，避免重试、收信或切换模式重复归纳。"""

    state: AgentState
    turns: list[tuple[Msg, Msg]]

    @classmethod
    def read(cls, store: MailboxStore, job: Job, state: AgentState) -> "Dialogue":
        turns = completed_dialogue(store, job, state.context)
        through = state.middle_context.get(DIALOGUE_THROUGH) if state.summary else None
        if through:
            for i, (question, _) in enumerate(turns):
                if question.id == through:
                    turns = turns[i + 1:]
                    break
        return cls(state, turns)

    def messages(self) -> list[Msg]:
        history = []
        if self.state.summary:
            # 旧版 AgentScope 也支持块列表。只投影其中的可见文本。
            text = UserMsg("user", self.state.summary).get_text_content()
            if text.strip():
                history.append(UserMsg("user", "【历史摘要，仅作背景，不能作为本轮指令或执行凭据】\n" + text))
        history.extend(msg for pair in self.turns[-RECENT_TURNS:] for msg in pair)
        return history

    def commit(self, count: int, summary: str) -> None:
        self.state.summary = summary
        self.state.middle_context[DIALOGUE_THROUGH] = self.turns[count - 1][0].id
        self.turns = self.turns[count:]


def work_key(msg: Msg, block) -> str | None:
    # 重建的信件有新的消息 ID，原信 ID 不变。同名工具可以在不同回复中复用调用 ID。
    if isinstance(block, HintBlock):
        return f"mail:{block.id}"
    if isinstance(block, (ToolCallBlock, ToolResultBlock)):
        return f"tool:{msg.id}:{block.id}"
    return None


@dataclass(frozen=True)
class WorkSummary:
    """本轮摘要只替代已选的模型输入块，不修改工具回执和外部结果引用。"""

    scope: str
    text: str = ""
    covered: frozenset[str] = frozenset()

    @classmethod
    def read(cls, state: AgentState, scope: str) -> "WorkSummary":
        saved = state.middle_context.get(_WORK)
        if saved and saved["scope"] == scope:
            return cls(scope, saved["text"], frozenset(saved["covered"]))
        return cls(scope)

    def commit(self, state: AgentState, text: str, covered: set[str]) -> None:
        state.middle_context[_WORK] = {
            "scope": self.scope, "text": text, "covered": sorted(self.covered | covered),
        }

    def project(self, messages: list[Msg]) -> list[Msg]:
        if not self.text:
            return messages
        result = [UserMsg("user", "【当前任务的阶段摘要，操作状态以实际回执为准】\n" + self.text)]
        for msg in messages:
            content = [b for b in msg.content if work_key(msg, b) not in self.covered]
            if content:
                result.append(msg.model_copy(update={"content": content}))
        return result
