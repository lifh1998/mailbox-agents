"""PostgreSQL 连接池。完整短事务独占一个连接，禁止跨异步等待。"""

import asyncio
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import local
from typing import ParamSpec, TypeVar

import psycopg
from psycopg import sql
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from core.contracts.identity import conversation_parts
from core.contracts.jobs import TERMINAL

from .migrations import migrate

RawConnection = psycopg.Connection[DictRow]
P = ParamSpec("P")
T = TypeVar("T")
TERMINAL_SQL = "(" + ",".join(map(repr, sorted(TERMINAL))) + ")"


class _Rows:
    """单条独立查询在归还连接前读完结果，游标不能交给下一个借用者。"""

    def __init__(self, cursor: psycopg.Cursor[DictRow]):
        self.rowcount = cursor.rowcount
        self._rows = iter(cursor.fetchall() if cursor.description else ())

    def __iter__(self) -> Iterator[DictRow]:
        return self._rows

    def fetchone(self) -> DictRow | None:
        return next(self._rows, None)

    def fetchall(self) -> list[DictRow]:
        return list(self._rows)


class Connection:
    """仓库共用的稳定入口。线程局部变量不会像 ContextVar 那样复制到子任务。"""

    def __init__(self, pool: ConnectionPool[RawConnection]):
        self._pool = pool
        self._local = local()

    @property
    def current(self) -> RawConnection | None:
        return getattr(self._local, "connection", None)

    @contextmanager
    def transaction(self) -> Iterator[RawConnection]:
        # 仓库显式使用 connection.transaction() 时要求真正的保存点。
        if (connection := self.current) is not None:
            with connection.transaction():
                yield connection
            return
        with self._pool.connection() as connection, connection.transaction():
            self._local.connection = connection
            try:
                yield connection
            finally:
                del self._local.connection

    def execute(self, query, params=None) -> psycopg.Cursor[DictRow] | _Rows:
        if (connection := self.current) is not None:
            return connection.execute(query, params)
        with self._pool.connection() as connection:
            return _Rows(connection.execute(query, params))


class PostgreSQLDatabase:
    """迁移和未声明范围的旧事务独占 schema，常规写入按会话或共享资源互斥。"""

    def __init__(self, dsn: str, schema: str = "mailbox", *, pool_size: int = 8) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("请提供 PostgreSQL 连接配置。")
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) or (
            schema.startswith("pg_") or schema == "information_schema"
        ):
            raise ValueError("PostgreSQL schema 名称无效，请使用小写字母、数字与下划线。")
        self.schema = schema
        self._scope = local()
        search_path = sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))

        def configure(connection: RawConnection) -> None:
            connection.execute(search_path)

        # 仅在交出连接前重试检活，业务事务一旦开始就不再重放。
        self._pool = ConnectionPool(
            dsn, open=True, min_size=1, max_size=pool_size, timeout=10,
            kwargs=dict(autocommit=True, row_factory=dict_row, connect_timeout=10, application_name="mailbox-agents"),
            configure=configure, check=ConnectionPool.check_connection,
        )
        self.connection = Connection(self._pool)
        try:
            with self.transaction():
                info = self.connection.current.info
                self._identity = f"{info.host}:{info.port}/{info.dbname}/{self.schema}"
                self._initialize_schema()
        except BaseException:
            self.close()
            raise

    @property
    def artifact_directory(self) -> Path:
        # 只取非敏感的实例信息。调整密码不影响磁盘路径，多个 schema 不会相互清理。
        key = sha256(self._identity.encode()).hexdigest()[:24]
        return Path(".demo-data") / "postgres" / f"{key}.artifacts"

    @property
    def in_transaction(self) -> bool:
        return self.connection.current is not None

    def _initialize_schema(self) -> None:
        db = self.connection
        if not db.execute(
            "SELECT 1 FROM pg_namespace WHERE nspname = %s", (self.schema,),
        ).fetchone():
            db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        migrate(db)

    def close(self) -> None:
        self._pool.close()

    async def run_sync(self, work: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """模型和事件发布仍在事件循环中，整段同步读写在同一工作线程内结束。"""
        if self.in_transaction:
            raise RuntimeError("请把整个事务交给工作线程。")
        pending = asyncio.create_task(asyncio.to_thread(work, *args, **kwargs))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # 工作线程不能中途取消。等提交或回滚结束，再允许释放租约及关闭存储。
            await asyncio.gather(pending, return_exceptions=True)
            raise

    def healthcheck(self) -> bool:
        try:
            with self._pool.connection(timeout=1) as connection, connection.transaction():
                connection.execute("SET LOCAL statement_timeout = '900ms'")
                return connection.execute("SELECT 1 FROM jobs LIMIT 0").rowcount == 0
        except psycopg.Error:
            return False

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        if self.in_transaction:
            yield
            return
        with self.connection.transaction():
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield

    @contextmanager
    def transaction(self, conversation: str | None = None, *, resource: str | None = None) -> Iterator[None]:
        """新旧事务可以嵌套。加锁顺序固定为 schema、会话、共享资源，不允许升级锁。"""
        if self.in_transaction:
            if not hasattr(self._scope, "exclusive"):
                raise RuntimeError("只读快照中不能开启写事务。")
            if conversation is not None and not self._scope.exclusive and self._scope.conversation != conversation:
                raise RuntimeError("当前事务不能跨会话写入。")
            if resource:
                self.lock_resource(resource)
            yield
            return
        with self._write(conversation, exclusive=conversation is None and resource is None):
            if resource:
                self.lock_resource(resource)
            yield

    def lock_resource(self, resource: str) -> None:
        if not self.in_transaction or not hasattr(self._scope, "exclusive"):
            raise RuntimeError("必须在事务中申请资源锁。")
        if self._scope.exclusive or resource in self._scope.resources:
            return
        if any(held > resource for held in self._scope.resources):
            raise RuntimeError("不能逆序申请共享资源锁。")
        # 文件额度和记忆版本分别按用户跨会话共享。全体用户的清理、回填和队列
        # 维护只独占对应的资源，不会阻塞无关的消息受理或续租。
        key = f"resource:{self.schema}:{resource}"
        if self._scope.conversation is not None:
            user, _ = conversation_parts(self._scope.conversation)
            self.connection.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))", (key,))
            key += ":" + user
        self.connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        self._scope.resources.add(resource)

    @contextmanager
    def try_conversation(self, conversation: str) -> Iterator[bool]:
        """队列遇到正在写入的会话时继续处理后续候选。"""
        if self.in_transaction:
            with self.transaction(conversation):
                yield True
            return
        with self._write(conversation, wait=False) as acquired:
            yield acquired

    @contextmanager
    def _write(self, conversation: str | None, *, exclusive: bool = False, wait: bool = True) -> Iterator[bool]:
        with self.connection.transaction() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            lock = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
            connection.execute(f"SELECT {lock}(hashtextextended(%s, 0))", ("mailbox:" + self.schema,))
            if conversation is not None:
                lock = "pg_advisory_xact_lock" if wait else "pg_try_advisory_xact_lock"
                result = connection.execute(
                    f"SELECT {lock}(hashtextextended(%s, 0)) AS acquired",
                    (f"conversation:{self.schema}:{conversation}",),
                ).fetchone()
                if not wait and not result["acquired"]:
                    yield False
                    return
            self._scope.exclusive = exclusive
            self._scope.conversation = conversation
            self._scope.resources = set()
            try:
                yield True
            finally:
                self._scope.__dict__.clear()
