"""SDK 快照的读写、清理和专家摘要留存。事务由调用方管理。"""

import sqlite3

from agentscope.state import AgentState

from core.agents.state import interrupt_pending, retained_memory
from core.domain.jobs import Job


class StateRepository:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def load(self, session_id: str) -> AgentState:
        row = self._db.execute(
            "SELECT state_json FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return AgentState(session_id=session_id)
        return AgentState.model_validate_json(row[0])

    def save(self, state: AgentState) -> None:
        self._db.execute(
            """INSERT INTO sessions (session_id, state_json) VALUES (?, ?)
            ON CONFLICT(session_id) DO UPDATE SET state_json = excluded.state_json""",
            (state.session_id, state.model_dump_json()),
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
            self._db.execute("DELETE FROM sessions WHERE session_id = ?", (actor,))
