"""客户端可见的团队信息、对话和交互请求。"""

from dataclasses import dataclass
from typing import get_args

from core.contracts.sessions import Answer, Decision, MessagePage, Mode, Question, SessionView, TurnAccepted
from core.features.session.manager import SessionManager


@dataclass(frozen=True)
class ChatService:
    sessions: SessionManager
    leader_name: str
    roster: tuple[tuple[str, str], ...] = ()
    examples: tuple[dict[str, str], ...] = ()

    def team_profile(self) -> dict:
        return {
            "leader": self.leader_name,
            "modes": list(get_args(Mode)),
            "members": [{"name": name, "description": description} for name, description in self.roster],
            **({"examples": self.examples} if self.examples else {}),
        }

    def get_session(self, session_id: str, limit: int | None = None) -> SessionView:
        if limit is None:
            return self.sessions.get(session_id)
        return self.sessions.queries.get_session(session_id, limit=limit)

    def message_page(self, session_id: str, before: int | None, limit: int) -> MessagePage:
        return self.sessions.queries.message_page(session_id, before=before, limit=limit)

    async def send_message(self, session_id: str, question: Question) -> TurnAccepted:
        return await self.sessions.submit(
            session_id, question.text, request_id=question.request_id, mode=question.mode,
        )

    async def submit_answer(self, session_id: str, answer: Answer) -> TurnAccepted:
        return await self.sessions.interactions.answer(session_id, answer)

    async def submit_approval(self, session_id: str, decision: Decision) -> TurnAccepted:
        return await self.sessions.interactions.decide(session_id, decision)
