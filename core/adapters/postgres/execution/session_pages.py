"""聊天投影与 SDK 状态原子保存。行号仅在同一会话内有效。"""

from hashlib import sha256

from agentscope.message import HintBlock
from agentscope.state import AgentState

from core.agents.message_projection import visible_messages
from core.schemas import ChatMessage, MessagePage

from ..database import Connection


class SessionPages:
    def __init__(self, db: Connection):
        self._db = db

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

    def update(self, state: AgentState, count: int | None, anchor: str | None) -> None:
        # SDK 会在同一回复内追加工具结果和新文本。只复用可验证的历史前缀，
        # 上一条尚可变的回复始终重算。若脚本重写了更早的消息，则从头建立投影。
        start = 0
        sealed = max(0, len(state.context) - 1)
        digest = sha256()
        for index, msg in enumerate(state.context[:sealed], 1):
            digest.update(msg.model_dump_json().encode())
            if index == count and digest.hexdigest() == anchor:
                start = index
        session = state.session_id
        self._db.execute(
            "DELETE FROM session_messages WHERE session_id = %s AND context_index >= %s", (session, start),
        )
        tail = state.context[start:]
        hints = [block.id for msg in tail for block in msg.content if isinstance(block, HintBlock)]
        reports = {row["id"] for row in self._db.execute(
            """SELECT payload::json ->> 'id' AS id FROM inbox WHERE dest = %s
               AND operation_key LIKE 'report:%%' AND acked AND (payload::json ->> 'id') = ANY(%s)""",
            (session, hints),
        )} if hints else set()
        indices, bodies = [], []
        for index, msg in enumerate(tail, start):
            for item in visible_messages(msg, reports):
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
            (sealed, digest.hexdigest(), session),
        )
