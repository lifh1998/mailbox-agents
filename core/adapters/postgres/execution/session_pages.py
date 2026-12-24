"""聊天投影与检查点原子保存。行号仅在同一会话内有效。"""

from core.contracts.checkpoints import Checkpoint, CheckpointCodec
from core.contracts.sessions import ChatMessage, MessagePage

from ..database import Connection


class SessionPages:
    def __init__(self, db: Connection, checkpoints: CheckpointCodec):
        self._db = db
        self._checkpoints = checkpoints

    def read(self, session_id: str, *, before: int | None, limit: int) -> MessagePage | None:
        rows = self._db.execute(
            """SELECT seq, message_json FROM session_messages
               WHERE session_id = %s AND seq < %s ORDER BY seq DESC LIMIT %s""",
            (session_id, before if before is not None else 2**63 - 1, limit + 1),
        ).fetchall()
        if not rows and self._db.execute(
            "SELECT 1 FROM sessions WHERE session_id = %s AND view_context_count IS NULL", (session_id,),
        ).fetchone():
            return None
        messages = []
        for row in reversed(rows[:limit]):
            item = ChatMessage.model_validate_json(row["message_json"])
            item.seq = row["seq"]
            messages.append(item)
        return MessagePage(messages=messages, next_before=messages[0].seq if len(rows) > limit else None)

    def update(self, state: Checkpoint, count: int | None, anchor: str | None) -> None:
        delta = self._checkpoints.message_delta(state, count, anchor)
        session = state.session_id
        self._db.execute(
            "DELETE FROM session_messages WHERE session_id = %s AND context_index >= %s", (session, delta.start),
        )
        hints = delta.hint_ids
        reports = {row["id"] for row in self._db.execute(
            """SELECT payload::json ->> 'id' AS id FROM inbox WHERE dest = %s
               AND operation_key LIKE 'report:%%' AND acked AND (payload::json ->> 'id') = ANY(%s)""",
            (session, hints),
        )} if hints else set()
        indices, bodies = [], []
        for index, item in delta.messages(reports):
            indices.append(index)
            bodies.append(item.model_dump_json(exclude_none=True))
        if bodies:
            self._db.execute(
                """INSERT INTO session_messages (session_id, seq, context_index, message_json)
                   SELECT %s, COALESCE((SELECT MAX(seq) FROM session_messages WHERE session_id = %s), 0) + pos,
                          idx, body
                   FROM unnest(%s::integer[], %s::text[]) WITH ORDINALITY AS page(idx, body, pos)""",
                (session, session, indices, bodies),
            )
        self._db.execute(
            "UPDATE sessions SET view_context_count = %s, view_anchor = %s WHERE session_id = %s",
            (delta.sealed, delta.anchor, session),
        )
