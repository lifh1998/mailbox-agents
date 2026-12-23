"""SDK 快照的读写、清理和专家摘要留存。事务由调用方管理。"""

from agentscope.state import AgentState

from core.agents.message_projection import pending_state
from core.agents.state import interrupt_pending, retained_memory
from core.agents.state_codec import StateCodec
from core.domain.identity import MEMBER_SEP, member_key
from core.domain.jobs import Job
from core.schemas import MessagePage

from ..database import Connection
from ..mailbox.roles import RoleRepository
from .session_pages import SessionPages


class StateRepository:
    def __init__(self, db: Connection, roles: RoleRepository) -> None:
        self._db = db
        self._roles = roles
        self._pages = SessionPages(db)

    def load(self, session_id: str) -> AgentState:
        row = self._db.execute(
            "SELECT state_json FROM sessions WHERE session_id = %s",
            (session_id,),
        ).fetchone()
        if row is None:
            return AgentState(session_id=session_id)
        return self._decode(session_id, row["state_json"])

    def load_pending(self, session_id: str) -> AgentState:
        row = self._db.execute(
            "SELECT pending_state_json, view_context_count FROM sessions WHERE session_id = %s", (session_id,),
        ).fetchone()
        if row and row["view_context_count"] is None:
            return self.load(session_id)
        if row and row["pending_state_json"]:
            return self._decode(session_id, row["pending_state_json"])
        return AgentState(session_id=session_id)

    def message_page(self, session_id: str, *, before: int | None, limit: int) -> MessagePage | None:
        return self._pages.read(session_id, before=before, limit=limit)

    def needs_projection(self, session_id: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM sessions WHERE session_id = %s AND view_context_count IS NULL", (session_id,),
        ).fetchone() is not None

    def project_legacy(self, session_id: str) -> None:
        # 进入独立写事务后再次检查。保留旧版 SDK JSON 原文，避免升级改写检查点。
        row = self._db.execute(
            "SELECT state_json FROM sessions WHERE session_id = %s AND view_context_count IS NULL FOR UPDATE",
            (session_id,),
        ).fetchone()
        if row is None:
            return
        state = self._decode(session_id, row["state_json"])
        if pending := pending_state(state):
            self._db.execute(
                "UPDATE sessions SET pending_state_json = %s WHERE session_id = %s",
                (StateCodec.encode(pending), session_id),
            )
        self._pages.update(state, None, None)

    def _decode(self, session_id: str, data: str) -> AgentState:
        state = StateCodec.decode(data, session_id)
        # SDK 按 reply_id 及作者名定位当前回复。改名后只投影其作者，不改审批调用与参数。
        reply = state.get_reply_message()
        if reply and session_id.endswith(member_key("", self._roles.address(reply.name))):
            reply.name = self._roles.display(reply.name)
        return state

    def save(self, state: AgentState) -> None:
        pending = pending_state(state)
        # 行锁在事务结束前一直持有。RETURNING 取的是上次投影的前缀，供本次增量写入。
        previous = self._db.execute(
            """INSERT INTO sessions (session_id, state_json, pending_state_json) VALUES (%s, %s, %s)
            ON CONFLICT(session_id) DO UPDATE SET state_json = excluded.state_json,
                pending_state_json = excluded.pending_state_json RETURNING view_context_count, view_anchor""",
            (state.session_id, StateCodec.encode(state), StateCodec.encode(pending) if pending else None),
        ).fetchone()
        if MEMBER_SEP not in state.session_id:
            self._pages.update(state, previous["view_context_count"], previous["view_anchor"])
        elif previous["view_context_count"] is None:
            # 专家仅需恢复自己的交互卡片，不能把私有正文复制到聊天投影。
            self._db.execute("UPDATE sessions SET view_context_count = 0 WHERE session_id = %s", (state.session_id,))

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
