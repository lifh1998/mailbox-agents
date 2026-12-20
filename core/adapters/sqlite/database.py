"""SQLite 连接所有权、建表迁移与可嵌套事务。"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

from core.domain.jobs import TERMINAL

SQLITE_TIMEOUT_SECONDS = 5
TERMINAL_SQL = "(" + ",".join(map(repr, sorted(TERMINAL))) + ")"


class SQLiteDatabase:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 所有数据库操作都在同一事件循环线程上同步完成，共用这一条连接。
        self._db = sqlite3.connect(path, timeout=SQLITE_TIMEOUT_SECONDS)
        self._db.row_factory = sqlite3.Row
        try:
            self._enable_wal()
            self._initialize_schema()
        except BaseException:
            self.close()
            raise

    @property
    def connection(self) -> sqlite3.Connection:
        return self._db

    def _enable_wal(self) -> None:
        # 多个 worker 首次打开数据库时，WAL 切换可能直接返回 SQLITE_BUSY。
        deadline = monotonic() + SQLITE_TIMEOUT_SECONDS
        while True:
            try:
                self._db.execute("PRAGMA journal_mode=WAL").fetchone()
                return
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                    raise
                sleep(0.05)

    def _initialize_schema(self) -> None:
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    dest TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_inbox_dest ON inbox(dest);
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    root_job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    conversation_id TEXT NOT NULL,
                    actor_session_key TEXT,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    turn_id TEXT NOT NULL,
                    input_json TEXT NOT NULL,
                    inbox_seq INTEGER UNIQUE,
                    request_id TEXT,
                    reply_id TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    input_bound INTEGER NOT NULL DEFAULT 0,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    effect_committed INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (conversation_id, kind, request_id)
                );
                CREATE TABLE IF NOT EXISTS interactions (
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
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    resolved_at TEXT,
                    effect_started_at TEXT,
                    effect_committed_at TEXT,
                    UNIQUE (conversation_id, reply_id, tool_call_id),
                    UNIQUE (conversation_id, kind, request_id)
                );
                CREATE INDEX IF NOT EXISTS ix_interactions_job ON interactions(job_id);
                CREATE UNIQUE INDEX IF NOT EXISTS ix_one_pending ON interactions(job_id) WHERE status = 'pending';
                CREATE INDEX IF NOT EXISTS ix_jobs_root ON jobs(root_job_id, status);
                CREATE INDEX IF NOT EXISTS ix_roots_by_session ON jobs(conversation_id) WHERE kind = 'root';
                CREATE INDEX IF NOT EXISTS ix_jobs_actor ON jobs(actor_session_key, status);
        """)
        with self.transaction():
            self._migrate()
            # 与取快照、领取任务的筛选条件一致，避免在长会话上扫描历史记录。
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS ix_active_by_session ON jobs(conversation_id, kind) "
                f"WHERE status NOT IN {TERMINAL_SQL}"
            )
            interaction_columns = {row[1] for row in self._db.execute("PRAGMA table_info(interactions)")}
            if "effect_output" not in interaction_columns:
                self._db.execute("ALTER TABLE interactions ADD COLUMN effect_output TEXT")
            job_columns = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
            for column, definition in (("owner_id", "TEXT"), ("lease_until", "REAL"), ("resume_kind", "TEXT")):
                if column not in job_columns:
                    self._db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {definition}")
            self._db.execute("CREATE INDEX IF NOT EXISTS ix_jobs_lease ON jobs(status, lease_until)")
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(inbox)")}
            for column, definition in (
                ("root_job_id", "TEXT"), ("source_job_id", "TEXT"),
                ("operation_key", "TEXT"), ("acked", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column not in columns:
                    self._db.execute(f"ALTER TABLE inbox ADD COLUMN {column} {definition}")
            self._db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_inbox_operation ON inbox(root_job_id, operation_key)"
            )
            self._db.execute("CREATE INDEX IF NOT EXISTS ix_inbox_source ON inbox(source_job_id)")

    def _migrate(self) -> None:
        """移除旧版 SQLite 事件表和单独保存的审批列。"""
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "turn_events" in tables:
            self._db.execute("DROP TABLE turn_events")
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(sessions)")}
        if "pending_json" in columns:
            self._db.execute("ALTER TABLE sessions DROP COLUMN pending_json")

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """同一视图需要多次查询，WAL 读事务避免拼接不同提交的状态。"""
        if self._db.in_transaction:
            yield
            return
        self._db.execute("BEGIN")
        with self._db:
            yield

    @contextmanager
    def transaction(self) -> Iterator[None]:
        # 跨进程的先读后写使用同一个短写事务。事务内无 await。
        if self._db.in_transaction:
            yield
            return
        self._db.execute("BEGIN IMMEDIATE")
        with self._db:
            yield
