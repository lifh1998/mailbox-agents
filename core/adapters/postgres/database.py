"""PostgreSQL 连接、团队模式和短事务。数据库调用之间不跨异步等待。"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow, dict_row

from core.domain.jobs import TERMINAL

Connection = psycopg.Connection[DictRow]
TERMINAL_SQL = "(" + ",".join(map(repr, sorted(TERMINAL))) + ")"


class PostgreSQLDatabase:
    """同一团队使用独立 schema。所有写入持有同一事务级锁，读者使用独立的一致快照。"""

    def __init__(self, dsn: str, schema: str = "mailbox") -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("请提供 PostgreSQL 连接配置。")
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) or (
            schema.startswith("pg_") or schema == "information_schema"
        ):
            raise ValueError("PostgreSQL schema 名称无效，请使用小写字母、数字与下划线。")
        self.schema = schema
        self.connection = psycopg.connect(
            dsn, autocommit=True, row_factory=dict_row, connect_timeout=10, application_name="mailbox-agents",
        )
        try:
            self.connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            with self.transaction():
                self._initialize_schema()
        except BaseException:
            self.close()
            raise

    @property
    def artifact_directory(self) -> Path:
        # 只取非敏感的实例信息。调整密码不影响磁盘路径，多个 schema 不会相互清理。
        info = self.connection.info
        identity = f"{info.host}:{info.port}/{info.dbname}/{self.schema}"
        key = sha256(identity.encode()).hexdigest()[:24]
        return Path(".demo-data") / "postgres" / f"{key}.artifacts"

    @property
    def in_transaction(self) -> bool:
        return self.connection.info.transaction_status != TransactionStatus.IDLE

    def _initialize_schema(self) -> None:
        db = self.connection
        if not db.execute(
            "SELECT 1 FROM pg_namespace WHERE nspname = %s", (self.schema,),
        ).fetchone():
            db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        db.execute(f"""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                state_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inbox (
                seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                dest TEXT NOT NULL,
                payload TEXT NOT NULL,
                root_job_id TEXT,
                source_job_id TEXT,
                operation_key TEXT,
                acked BOOLEAN NOT NULL DEFAULT FALSE
            );
            ALTER TABLE inbox ADD COLUMN IF NOT EXISTS root_job_id TEXT,
                              ADD COLUMN IF NOT EXISTS source_job_id TEXT,
                              ADD COLUMN IF NOT EXISTS operation_key TEXT,
                              ADD COLUMN IF NOT EXISTS acked BOOLEAN NOT NULL DEFAULT FALSE;
            CREATE INDEX IF NOT EXISTS ix_inbox_dest ON inbox(dest);
            CREATE UNIQUE INDEX IF NOT EXISTS ix_inbox_operation ON inbox(root_job_id, operation_key);
            CREATE INDEX IF NOT EXISTS ix_inbox_source ON inbox(source_job_id);

            CREATE TABLE IF NOT EXISTS jobs (
                ordinal BIGINT GENERATED ALWAYS AS IDENTITY,
                job_id TEXT PRIMARY KEY,
                root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                conversation_id TEXT NOT NULL,
                actor_session_key TEXT,
                kind TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                turn_id TEXT NOT NULL,
                input_json TEXT NOT NULL,
                inbox_seq BIGINT UNIQUE REFERENCES inbox(seq),
                request_id TEXT,
                reply_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                input_bound BOOLEAN NOT NULL DEFAULT FALSE,
                retryable BOOLEAN NOT NULL DEFAULT FALSE,
                last_error TEXT,
                cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
                effect_committed BOOLEAN NOT NULL DEFAULT FALSE,
                owner_id TEXT,
                lease_until DOUBLE PRECISION,
                resume_kind TEXT,
                UNIQUE (conversation_id, kind, request_id)
            );
            ALTER TABLE jobs ADD COLUMN IF NOT EXISTS resume_kind TEXT;
            CREATE INDEX IF NOT EXISTS ix_jobs_root ON jobs(root_job_id, status);
            CREATE INDEX IF NOT EXISTS ix_roots_by_session ON jobs(conversation_id, ordinal DESC) WHERE kind = 'root';
            CREATE INDEX IF NOT EXISTS ix_jobs_actor ON jobs(actor_session_key, status);
            CREATE INDEX IF NOT EXISTS ix_jobs_lease ON jobs(status, lease_until);
            CREATE INDEX IF NOT EXISTS ix_active_by_session ON jobs(conversation_id, kind)
                WHERE status NOT IN {TERMINAL_SQL};

            CREATE TABLE IF NOT EXISTS interactions (
                ordinal BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                conversation_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('approval','clarification')),
                reply_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                request_json TEXT NOT NULL,
                response_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','resolved','cancelled')),
                request_id TEXT,
                paused_turn_id TEXT NOT NULL,
                turn_id TEXT UNIQUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                resolved_at TIMESTAMPTZ,
                effect_started_at TIMESTAMPTZ,
                effect_committed_at TIMESTAMPTZ,
                effect_output TEXT,
                UNIQUE (conversation_id, reply_id, tool_call_id),
                UNIQUE (conversation_id, kind, request_id)
            );
            ALTER TABLE interactions ADD COLUMN IF NOT EXISTS effect_output TEXT;
            CREATE INDEX IF NOT EXISTS ix_interactions_job ON interactions(job_id);
            CREATE UNIQUE INDEX IF NOT EXISTS ix_one_pending ON interactions(job_id) WHERE status = 'pending';
        """)

    def close(self) -> None:
        self.connection.close()

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        if self.in_transaction:
            yield
            return
        with self.connection.transaction():
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield

    @contextmanager
    def transaction(self) -> Iterator[None]:
        # 多个仓库方法可加入同一写事务。锁随提交、回滚或连接关闭自动释放。
        if self.in_transaction:
            yield
            return
        with self.connection.transaction():
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            self.connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("mailbox:" + self.schema,),
            )
            yield
