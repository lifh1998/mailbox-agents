"""将成功根任务的公开问答投影为有保留期的检索片段。"""

import logging
from hashlib import sha256
from itertools import groupby
from time import time

from agentscope.state import AgentState
from psycopg.rows import DictRow

from core.agents.messages import final_answers
from core.agents.state_codec import StateCodec
from core.domain.disclosure import is_sensitive
from core.domain.identity import conversation_parts
from core.domain.memory import MEMORY_TOOLS, MemoryEntry, normalize
from core.domain.memory_history import HistoryPassage

from .database import PostgreSQLDatabase
from .memory_index import PostgreSQLMemoryIndexQueue

logger = logging.getLogger(__name__)
_LENGTH = 800
_OVERLAP = 80

# 每次读取和索引投递都检查根任务和最终答复的归属，不能用一个向量 ID 越权。
_LIVE = """
    SELECT h.memory_id, h.user_id, h.session_id, h.root_id, h.question, h.answer,
           h.created_at, h.expires_at, h.part, r.conversation_id
    FROM memory_history h
    JOIN jobs r ON r.job_id=h.root_id AND r.kind='root' AND r.status='succeeded'
    JOIN jobs a ON a.job_id=h.answer_job_id AND a.root_job_id=r.job_id
        AND a.conversation_id=r.conversation_id AND a.actor_session_key=r.conversation_id
        AND a.status='succeeded'
    WHERE h.expires_at>%s
"""

_SOURCES = """
    SELECT r.job_id, r.conversation_id, r.input_json::json->>'text' AS question,
           req.seq, f.timestamp AS created_at
    FROM jobs r
    JOIN execution_events req ON req.root_job_id=r.job_id AND req.kind='request'
    JOIN execution_events f ON f.root_job_id=r.job_id AND f.kind='finish' AND f.name='succeeded'
    WHERE r.kind='root' AND r.status='succeeded' AND f.timestamp>%s
        AND NOT EXISTS (SELECT 1 FROM memory_history h WHERE h.root_id=r.job_id)
        AND NOT EXISTS (SELECT 1 FROM expired_history_roots x WHERE x.root_id=r.job_id)
        AND NOT EXISTS (
            SELECT 1 FROM execution_events e WHERE e.root_job_id=r.job_id
            AND e.kind='tool_call' AND e.name=ANY(%s)
        )
        AND NOT EXISTS (
            SELECT 1 FROM jobs j JOIN interactions i ON i.job_id=j.job_id
            WHERE j.root_job_id=r.job_id AND i.kind='approval' AND i.request_json::json->>'name'=ANY(%s)
        )
"""


class PostgreSQLMemoryHistory:
    def __init__(self, database: PostgreSQLDatabase, index_queue: PostgreSQLMemoryIndexQueue):
        self._db = database.connection
        self._transaction = database.transaction
        self._index = index_queue
        self._retention = 0
        with self._transaction():
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS memory_history (
                    memory_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    root_id TEXT NOT NULL REFERENCES jobs(job_id),
                    answer_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    expires_at DOUBLE PRECISION NOT NULL,
                    part INTEGER NOT NULL,
                    UNIQUE(root_id, part)
                );
                CREATE INDEX IF NOT EXISTS ix_history_owner
                    ON memory_history(user_id, created_at DESC, root_id, part);
                CREATE INDEX IF NOT EXISTS ix_history_expiry ON memory_history(expires_at);
                CREATE TABLE IF NOT EXISTS expired_history_roots (
                    root_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS memory_history_blocks (
                    user_id TEXT NOT NULL,
                    source_root_id TEXT NOT NULL,
                    digest BYTEA NOT NULL,
                    length INTEGER NOT NULL,
                    through_seq BIGINT NOT NULL,
                    PRIMARY KEY(user_id, source_root_id, digest)
                )
            """)

    def configure(self, *, enabled: bool, days: int, backfill: bool) -> None:
        self._retention = days * 86400 if enabled else 0
        self._index.history_lookup = self._index_record if enabled else None
        with self._transaction():
            if enabled:
                self._db.execute("""
                    UPDATE memory_history SET expires_at=created_at+%s WHERE expires_at>created_at+%s
                """, (self._retention, self._retention))
            self.expire()
            if enabled and backfill:
                self._project_sources()

    def project(self, root_id: str, state: AgentState | None = None) -> None:
        """正常结算使用保存点隔离可选投影，不能因历史写入失败丢掉主任务。"""
        if not self._retention:
            return
        try:
            with self._db.transaction():
                self._project_sources(root_id, state)
        except Exception as exc:
            logger.warning("历史问答投影跳过 (%s)。", type(exc).__name__)

    def _project_sources(self, root_id: str | None = None, state: AgentState | None = None) -> None:
        tools = list(MEMORY_TOOLS)
        args = (time() - self._retention, tools, tools)
        query = _SOURCES
        if root_id is not None:
            query += " AND r.job_id=%s"
            args += (root_id,)
        # 按会话只解码一次快照，不从执行轨迹拼接模型草稿。
        sources = self._db.execute(query + " ORDER BY r.conversation_id, req.seq", args)
        for conversation, group in groupby(sources, lambda row: row["conversation_id"]):
            snapshot = state
            if snapshot is None:
                data = self._db.execute("SELECT state_json FROM sessions WHERE session_id=%s", (conversation,)).fetchone()
                if not data:
                    continue
                try:
                    snapshot = StateCodec.decode(data["state_json"], conversation)
                except ValueError:
                    continue
            if snapshot.session_id != conversation:
                continue
            answers = final_answers(snapshot.context, root_id)
            for row in group:
                if result := answers.get(row["job_id"]):
                    self._insert(row, *result)

    def _insert(self, row: DictRow, answer_job: str, answer: str) -> None:
        question = row["question"]
        if (not question or not question.strip() or len(question) > 1500 or not answer_job or not answer
                or is_sensitive(question + "\n" + answer)):
            return
        root = row["job_id"]
        conversation = row["conversation_id"]
        user, session = conversation_parts(conversation)
        if not self._db.execute("""
            SELECT 1 FROM jobs WHERE job_id=%s AND root_job_id=%s AND conversation_id=%s
            AND actor_session_key=conversation_id AND status='succeeded'
        """, (answer_job, root, conversation)).fetchone() or self._blocked(user, row, answer):
            return
        created = row["created_at"]
        for part, start in enumerate(range(0, len(answer), _LENGTH - _OVERLAP), 1):
            passage = HistoryPassage(f"hist_{root}_{part}", user, session, root, question,
                                     answer[start:start + _LENGTH], created, created + self._retention, part)
            self._db.execute("""
                INSERT INTO memory_history
                    (memory_id,user_id,session_id,root_id,answer_job_id,question,answer,created_at,expires_at,part)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (passage.memory_id, user, session, root, answer_job, question, passage.answer,
                  created, passage.expires_at, part))
            self._index.enqueue(passage)
            if start + _LENGTH >= len(answer):
                break

    def expire(self) -> None:
        """读取按截止时间即时过滤，定时任务和启动清理收回物理空间。"""
        with self._transaction():
            # 与去除原文同事务留下来源编号。扩大保留期时也不重新编码已过期问答。
            rows = self._db.execute("""
                WITH expired AS (
                    DELETE FROM memory_history WHERE expires_at<=%s RETURNING memory_id, root_id
                ), marked AS (
                    INSERT INTO expired_history_roots(root_id)
                    SELECT DISTINCT root_id FROM expired ON CONFLICT DO NOTHING
                )
                SELECT memory_id FROM expired
            """, (time(),))
            for row in rows:
                self._index.retire(row["memory_id"], 1)

    def forget(self, item: MemoryEntry) -> None:
        """在记忆更新或删除的原事务中，仅撤销关联问答。重叠片段需还原后再做跨段匹配。"""
        needles = {normalize(item.content), normalize(item.memory_id)}
        for needle in needles:
            self._db.execute("""
                INSERT INTO memory_history_blocks(user_id,source_root_id,digest,length,through_seq)
                VALUES (%s,%s,%s,%s,(SELECT COALESCE(MAX(seq),0) FROM execution_events))
                ON CONFLICT (user_id, source_root_id, digest) DO UPDATE SET through_seq=excluded.through_seq
            """, (item.user_id, item.source_root_id, sha256(needle.encode()).digest(), len(needle)))
        rows = self._db.execute("""
            SELECT root_id, question, answer FROM memory_history WHERE user_id=%s ORDER BY root_id, part
        """, (item.user_id,))
        for root, group in groupby(rows, lambda row: row["root_id"]):
            first = next(group)
            full = first["answer"] + "".join(row["answer"][_OVERLAP:] for row in group)
            texts = (normalize(first["question"]), normalize(full))
            if root == item.source_root_id or any(needle in text for needle in needles for text in texts):
                for row in self._db.execute("DELETE FROM memory_history WHERE root_id=%s RETURNING memory_id", (root,)):
                    self._index.retire(row["memory_id"], 1)

    def _blocked(self, user: str, row: DictRow, answer: str) -> bool:
        """仅回填或并发中的旧任务需比对遗忘摘要，禁止另存被遗忘的原文。"""
        # 旧版遗忘记录缺少来源和原文长度，无法定位具体片段。仅回填时保守跳过该次遗忘前
        # 已受理的旧问题。带定向屏蔽记录的新版本不需要扩大范围。
        if self._db.execute("""
            SELECT 1 FROM memory_forgetting f WHERE f.user_id=%s AND f.through_seq>=%s
            AND NOT EXISTS (
                SELECT 1 FROM memory_history_blocks b WHERE b.user_id=f.user_id
                AND encode(b.digest, 'hex')=f.content_hash AND b.through_seq>=f.through_seq
            ) LIMIT 1
        """, (user, row["seq"])).fetchone():
            return True
        blocks = self._db.execute("""
            SELECT source_root_id,digest,length FROM memory_history_blocks
            WHERE user_id=%s AND through_seq>=%s ORDER BY length
        """, (user, row["seq"]))
        if not blocks.rowcount:
            return False
        texts = (normalize(row["question"]), normalize(answer))
        for size, group in groupby(blocks, lambda block: block["length"]):
            digests = set()
            for block in group:
                if block["source_root_id"] == row["job_id"]:
                    return True
                digests.add(block["digest"])
            for text in texts:
                if any(sha256(text[i:i + size].encode()).digest() in digests for i in range(len(text) - size + 1)):
                    return True
        return False

    @staticmethod
    def _passage(row: DictRow | None) -> HistoryPassage | None:
        if row and conversation_parts(row.pop("conversation_id")) == (row["user_id"], row["session_id"]):
            return HistoryPassage(**row)
        return None

    def _index_record(self, memory_id: str, now: float) -> HistoryPassage | None:
        return self._passage(self._db.execute(_LIVE + " AND h.memory_id=%s", (now, memory_id)).fetchone())

    def find(self, user_id: str, exclude_session_id: str, memory_id: str) -> HistoryPassage | None:
        if not self._retention:
            return None
        row = self._db.execute(_LIVE + " AND h.user_id=%s AND h.session_id<>%s AND h.memory_id=%s",
                               (time(), user_id, exclude_session_id, memory_id)).fetchone()
        return self._passage(row)

    def candidates(self, user_id: str, exclude_session_id: str, limit: int = 500) -> list[HistoryPassage]:
        if not self._retention:
            return []
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("历史候选范围无效。")
        rows = self._db.execute(_LIVE + """
            AND h.user_id=%s AND h.session_id<>%s ORDER BY h.created_at DESC, h.root_id, h.part LIMIT %s
        """, (time(), user_id, exclude_session_id, limit))
        return [item for row in rows if (item := self._passage(row))]
