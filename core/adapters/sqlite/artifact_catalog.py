"""角色可见性和快照索引。目录、读取、附件转交共用同一授权条件。"""

import json
import sqlite3
from dataclasses import dataclass

from core.domain.artifacts import PROTECTED_KINDS, Artifact, ArtifactError, ArtifactKind, ArtifactScope, is_artifact_id
from core.domain.identity import DEFAULT_USER_ID, conversation_parts
from core.domain.jobs import TERMINAL, Job

from .database import SQLiteDatabase

UNAVAILABLE = "该结果不可用、无权访问或已过期。"
_FIELDS = ", ".join(f"a.{field}" for field in Artifact.__dataclass_fields__)
ACTIVE_ROOTS = f"SELECT job_id FROM jobs WHERE kind = 'root' AND status NOT IN ({','.join(map(repr, sorted(TERMINAL)))})"
PERMANENT = f"(a.pinned = 1 OR a.kind IN ({','.join(repr(k.value) for k in sorted(PROTECTED_KINDS))}))"
# 原会话在请求开始时仍有效的快照延续至该轮结束。其他会话需在过期前已读取或收到附件。
_HELD = """
    EXISTS (SELECT 1 FROM jobs AS r
        WHERE r.job_id IN ({active}) AND ({audience}) AND (
            r.job_id = a.root_job_id
            OR EXISTS (SELECT 1 FROM artifact_refs AS f
                       WHERE f.result_id = a.result_id AND f.root_job_id = r.job_id)
            OR (r.conversation_id = a.conversation_id AND EXISTS (
                SELECT 1 FROM execution_events AS e WHERE e.root_job_id = r.job_id
                AND e.kind = 'request' AND e.timestamp < a.expires_at
            ))
        )
    )
"""
HELD = _HELD.format(active=ACTIVE_ROOTS, audience="1")
_READER_HELD = _HELD.format(active=ACTIVE_ROOTS, audience="r.conversation_id = :session")
_AUTHORIZED = f"""
    a.user_id = :user AND a.kind != 'evidence'
    AND (a.scope = 'user' OR (a.conversation_id = :session AND (
        a.scope = 'session' OR a.actor_session_key = :actor OR EXISTS (
            SELECT 1 FROM artifact_mail AS m JOIN inbox AS i ON i.seq = m.inbox_seq
            WHERE m.result_id = a.result_id AND i.dest = :actor AND i.acked = 1
        )
    )))
    AND (a.scope != 'task' OR (a.root_job_id = :root AND a.root_job_id IN ({ACTIVE_ROOTS})))
    AND (a.expires_at > :now OR {PERMANENT} OR {_READER_HELD})
"""


@dataclass(frozen=True)
class Audience:
    conversation_id: str
    actor: str
    root_id: str | None = None

    @classmethod
    def of(cls, job: Job) -> "Audience":
        if not job.actor_session_key:
            raise ArtifactError(UNAVAILABLE)
        return cls(job.conversation_id, job.actor_session_key, job.root_job_id)

    @property
    def user_id(self) -> str:
        return conversation_parts(self.conversation_id)[0]

    def parameters(self, now: float) -> dict:
        return dict(user=self.user_id, session=self.conversation_id, actor=self.actor, root=self.root_id, now=now)


def _item(row: sqlite3.Row) -> Artifact:
    values = {key: row[key] for key in Artifact.__dataclass_fields__}
    values.update(
        scope=ArtifactScope(row["scope"]), kind=ArtifactKind(row["kind"]),
        pinned=bool(row["pinned"]), sources=tuple(json.loads(row["sources"])),
    )
    return Artifact(**values)


class ArtifactCatalog:
    """按调用登记不可变原件。可见范围与收藏状态可以由其拥有者修改。"""

    def __init__(self, db: SQLiteDatabase):
        self._db = db.connection
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS artifacts (
                result_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                actor_session_key TEXT NOT NULL,
                root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                reply_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                digest TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                user_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                kind TEXT NOT NULL,
                original_mode TEXT NOT NULL,
                name TEXT NOT NULL,
                pinned INTEGER NOT NULL,
                accessed_at REAL NOT NULL,
                sources TEXT NOT NULL,
                UNIQUE(job_id, reply_id, call_id)
            );
            CREATE INDEX IF NOT EXISTS ix_artifact_session ON artifacts(conversation_id, created_at);
            CREATE INDEX IF NOT EXISTS ix_artifact_expiry ON artifacts(expires_at);
            CREATE TABLE IF NOT EXISTS artifact_mail (
                result_id TEXT NOT NULL REFERENCES artifacts(result_id),
                inbox_seq INTEGER NOT NULL REFERENCES inbox(seq),
                PRIMARY KEY(result_id, inbox_seq)
            );
            CREATE TABLE IF NOT EXISTS artifact_usage (
                root_job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                reads INTEGER NOT NULL
            );
        """)

        with db.transaction():
            self._migrate()

    def _migrate(self) -> None:
        columns = {r[1] for r in self._db.execute("PRAGMA table_info(artifacts)")}
        for field, definition in (
            ("user_id", f"TEXT NOT NULL DEFAULT '{DEFAULT_USER_ID}'"),
            ("scope", "TEXT NOT NULL DEFAULT 'agent'"), ("kind", "TEXT NOT NULL DEFAULT 'tool'"),
            ("original_mode", "TEXT NOT NULL DEFAULT 'agent:tool'"),
            ("name", "TEXT NOT NULL DEFAULT 'result.txt'"), ("pinned", "INTEGER NOT NULL DEFAULT 0"),
            ("accessed_at", "REAL NOT NULL DEFAULT 0"), ("sources", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if field not in columns:
                self._db.execute(f"ALTER TABLE artifacts ADD COLUMN {field} {definition}")
        if "kind" not in columns:
            self._db.execute("""
                UPDATE artifacts AS a SET kind = 'evidence', original_mode = 'agent:evidence'
                WHERE EXISTS (SELECT 1 FROM interactions AS i WHERE i.kind = 'approval'
                    AND i.job_id = a.job_id AND i.reply_id = a.reply_id AND i.tool_call_id = a.call_id)
            """)
        self._db.execute("CREATE INDEX IF NOT EXISTS ix_artifacts_owner ON artifacts(user_id, created_at)")
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS artifact_refs (
                result_id TEXT NOT NULL REFERENCES artifacts(result_id),
                root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                PRIMARY KEY(result_id, root_job_id)
            )
        """)
        if "user_id" not in columns:
            # 旧版只使用本地身份。关联信件仍需补齐在途保护引用。
            self._db.execute("""
                INSERT OR IGNORE INTO artifact_refs (result_id, root_job_id)
                SELECT m.result_id, i.root_job_id FROM artifact_mail m JOIN inbox i ON m.inbox_seq = i.seq
                WHERE i.root_job_id IS NOT NULL
            """)

    def visible(self, audience: Audience, limit: int, offset: int, now: float) -> list[Artifact]:
        if type(limit) is not int or type(offset) is not int or not 0 <= offset < 2**63 or limit < 0:
            raise ArtifactError("结果分页参数无效。")
        rows = self._db.execute(
            f"""SELECT {_FIELDS} FROM artifacts AS a WHERE {_AUTHORIZED}
                ORDER BY a.created_at DESC, a.rowid DESC LIMIT :limit OFFSET :offset""",
            # HTTP 每页最多 100 条，另取 1 条判断还有下一页。
            {**audience.parameters(now), "limit": min(limit, 101), "offset": offset},
        )
        return [_item(row) for row in rows]

    def source(
        self, audience: Audience, result_id: str, now: float, *, evidence_job: str | None = None,
    ) -> tuple[Artifact, str]:
        if not is_artifact_id(result_id):
            raise ArtifactError(UNAVAILABLE)
        condition = _AUTHORIZED
        if evidence_job:
            condition = """a.job_id = :job AND a.user_id = :user AND a.conversation_id = :session
                           AND a.actor_session_key = :actor AND a.root_job_id = :root"""
        row = self._db.execute(
            f"SELECT {_FIELDS}, a.digest FROM artifacts AS a WHERE a.result_id = :id AND {condition}",
            {**audience.parameters(now), "id": result_id, "job": evidence_job},
        ).fetchone()
        if not row:
            raise ArtifactError(UNAVAILABLE)
        return _item(row), row["digest"]

    def existing(self, item: Artifact, digest: str) -> Artifact | None:
        row = self._db.execute(
            f"""SELECT {_FIELDS}, a.digest, a.original_mode FROM artifacts AS a
                WHERE job_id = ? AND reply_id = ? AND call_id = ?""",
            (item.job_id, item.reply_id, item.call_id),
        ).fetchone()
        if row is None:
            return None
        old = _item(row)
        if (row["digest"] != digest or row["original_mode"] != f"{item.scope}:{item.kind}"
                or old.tool_name != item.tool_name or old.name != item.name or old.sources != item.sources):
            raise ArtifactError("同一工具调用已保存不同结果，不能覆盖原件。")
        return old

    def register(self, audience: Audience, item: Artifact, digest: str) -> None:
        self._db.execute(
            """INSERT INTO artifacts(result_id, conversation_id, actor_session_key, root_job_id,
                    job_id, reply_id, call_id, tool_name, size_bytes, digest, created_at, expires_at,
                    user_id, scope, kind, original_mode, name, pinned, accessed_at, sources)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (item.result_id, audience.conversation_id, audience.actor, audience.root_id,
             item.job_id, item.reply_id, item.call_id, item.tool_name, item.size_bytes, digest,
             item.created_at, item.expires_at, audience.user_id, item.scope, item.kind,
             f"{item.scope}:{item.kind}", item.name, item.pinned, item.created_at, json.dumps(item.sources)),
        )

    def touch(self, audience: Audience, result_id: str, now: float) -> None:
        self._db.execute("UPDATE artifacts SET accessed_at = ? WHERE result_id = ?", (now, result_id))
        if audience.root_id:
            self._db.execute(
                "INSERT OR IGNORE INTO artifact_refs(result_id, root_job_id) VALUES (?, ?)",
                (result_id, audience.root_id),
            )

    def owned(self, job: Job, result_id: str, now: float) -> Artifact:
        item, _ = self.source(Audience.of(job), result_id, now)
        if not self._db.execute(
            "SELECT 1 FROM artifacts WHERE result_id=? AND conversation_id=? AND actor_session_key=?",
            (result_id, job.conversation_id, job.actor_session_key),
        ).fetchone():
            raise ArtifactError("只有原会话的创建角色可以管理文件。")
        if item.scope == ArtifactScope.TASK:
            raise ArtifactError("任务临时文件不能收藏或共享。")
        return item
