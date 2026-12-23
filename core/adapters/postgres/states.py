"""SDK 快照的读写、清理和专家摘要留存。事务由调用方管理。"""

from agentscope.state import AgentState

from core.agents.state import interrupt_pending, retained_memory
from core.agents.state_codec import StateCodec
from core.domain.identity import member_key
from core.domain.jobs import Job

from .database import Connection
from .roles import RoleRepository


class StateRepository:
    def __init__(self, db: Connection, roles: RoleRepository) -> None:
        self._db = db
        self._roles = roles

    def load(self, session_id: str) -> AgentState:
        row = self._db.execute(
            "SELECT state_json FROM sessions WHERE session_id = %s",
            (session_id,),
        ).fetchone()
        if row is None:
            return AgentState(session_id=session_id)
        state = StateCodec.decode(row["state_json"], session_id)
        # SDK 按 reply_id 及作者名定位当前回复。改名后只投影其作者，不改审批调用与参数。
        reply = state.get_reply_message()
        if reply and session_id.endswith(member_key("", self._roles.address(reply.name))):
            reply.name = self._roles.display(reply.name)
        return state

    def save(self, state: AgentState) -> None:
        self._db.execute(
            """INSERT INTO sessions (session_id, state_json) VALUES (%s, %s)
            ON CONFLICT(session_id) DO UPDATE SET state_json = excluded.state_json""",
            (state.session_id, StateCodec.encode(state)),
        )

    def interrupt(self, job: Job) -> None:
        state = self.load(job.actor_session_key)
        if interrupt_pending(state, job):
            self.save(state)

    def release_member(self, actor: str, state: AgentState | None) -> None:
        memory = retained_memory(state or self.load(actor))
        if memory:
            self.save(memory)
        else:
            self._db.execute("DELETE FROM sessions WHERE session_id = %s", (actor,))
