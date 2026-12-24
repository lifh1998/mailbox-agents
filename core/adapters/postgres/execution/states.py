"""检查点的读写、清理和专家摘要留存。事务由调用方管理。"""

from core.contracts.checkpoints import Checkpoint, CheckpointCodec
from core.contracts.identity import MEMBER_SEP, member_key
from core.contracts.jobs import Job
from core.contracts.sessions import MessagePage

from ..database import Connection
from ..mailbox.roles import RoleRepository
from .session_pages import SessionPages


class StateRepository:
    def __init__(self, db: Connection, roles: RoleRepository, checkpoints: CheckpointCodec) -> None:
        self._db = db
        self._roles = roles
        self.checkpoints = checkpoints
        self._pages = SessionPages(db, checkpoints)

    def load(self, session_id: str) -> Checkpoint:
        row = self._db.execute(
            "SELECT state_json FROM sessions WHERE session_id = %s",
            (session_id,),
        ).fetchone()
        if row is None:
            return self.checkpoints.empty(session_id)
        return self._decode(session_id, row["state_json"])

    def load_pending(self, session_id: str) -> Checkpoint:
        row = self._db.execute(
            "SELECT pending_state_json, view_context_count FROM sessions WHERE session_id = %s", (session_id,),
        ).fetchone()
        if row and row["view_context_count"] is None:
            return self.load(session_id)
        if row and row["pending_state_json"]:
            return self._decode(session_id, row["pending_state_json"])
        return self.checkpoints.empty(session_id)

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
        if pending := self.checkpoints.pending(state):
            self._db.execute(
                "UPDATE sessions SET pending_state_json = %s WHERE session_id = %s",
                (self.checkpoints.encode(pending), session_id),
            )
        self._pages.update(state, None, None)

    def _decode(self, session_id: str, data: str) -> Checkpoint:
        # 仅同一专家的旧名可以替换为当前显示名。
        def author(name: str) -> str:
            if session_id.endswith(member_key("", self._roles.address(name))):
                return self._roles.display(name)
            return name

        return self.checkpoints.decode(data, session_id, author=author)

    def save(self, state: Checkpoint) -> None:
        pending = self.checkpoints.pending(state)
        # 行锁在事务结束前一直持有。RETURNING 取的是上次投影的前缀，供本次增量写入。
        previous = self._db.execute(
            """INSERT INTO sessions (session_id, state_json, pending_state_json) VALUES (%s, %s, %s)
            ON CONFLICT(session_id) DO UPDATE SET state_json = excluded.state_json,
                pending_state_json = excluded.pending_state_json RETURNING view_context_count, view_anchor""",
            (state.session_id, self.checkpoints.encode(state), self.checkpoints.encode(pending) if pending else None),
        ).fetchone()
        if MEMBER_SEP not in state.session_id:
            self._pages.update(state, previous["view_context_count"], previous["view_anchor"])
        elif previous["view_context_count"] is None:
            # 专家仅需恢复自己的交互卡片，不能把私有正文复制到聊天投影。
            self._db.execute("UPDATE sessions SET view_context_count = 0 WHERE session_id = %s", (state.session_id,))

    def interrupt(self, job: Job) -> None:
        state = self.load(job.actor_session_key)
        if self.checkpoints.interrupt_pending(state, job):
            self.save(state)

    def release_member(self, actor: str, state: Checkpoint | None) -> None:
        memory = self.checkpoints.retained_memory(state or self.load(actor))
        if memory:
            self.save(memory)
        else:
            self._db.execute("DELETE FROM sessions WHERE session_id = %s", (actor,))
