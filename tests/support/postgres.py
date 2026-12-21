"""独立 PostgreSQL 验收库。临时路径仅作为用例命名空间和原件目录。"""

import atexit
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from core.adapters.artifacts import LocalArtifactBackend
from core.adapters.postgres import PostgreSQLStorage

_prefix = f"test_mailbox_{uuid4().hex[:16]}_"
_schemas: set[str] = set()
_lock = Lock()
_dsn = ""


def _cleanup() -> None:
    if _schemas:
        with psycopg.connect(_dsn, autocommit=True) as db:
            for name in _schemas:
                if name.startswith(_prefix):
                    db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


def test_dsn() -> str:
    """不读取生产连接变量。无显式测试地址时仅使用临时本机进程。"""
    global _dsn
    with _lock:
        if not _dsn:
            _dsn = os.environ.get("TEST_POSTGRES_DSN", "")
            if not _dsn:
                import pgserver

                temp = TemporaryDirectory(prefix="team-pg-")
                atexit.register(temp.cleanup)
                _dsn = pgserver.get_server(Path(temp.name) / "data").get_uri()
            atexit.register(_cleanup)
        return _dsn


def schema_for(path: Path) -> str:
    name = _prefix + sha256(str(path.resolve()).encode()).hexdigest()[:20]
    with _lock:
        _schemas.add(name)
    return name


@contextmanager
def connect(path: Path) -> Iterator[psycopg.Connection]:
    """供表升级与故障注入测试使用。"""
    schema = sql.Identifier(schema_for(path))
    with psycopg.connect(test_dsn(), autocommit=True, row_factory=dict_row) as db:
        db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
        db.execute(sql.SQL("SET search_path TO {}").format(schema))
        yield db


class TestStorage(PostgreSQLStorage):
    __test__ = False

    def __init__(self, path: Path, **kwargs):
        self.path = Path(path)
        if kwargs.get("artifact_backend") is None:
            kwargs["artifact_backend"] = LocalArtifactBackend(self.path.with_name(self.path.name + ".artifacts"))
        super().__init__(test_dsn(), schema=schema_for(self.path), **kwargs)


def test_factory(path: Path) -> Callable[[], TestStorage]:
    """让宿主在自己的生命周期中打开与测试数据共用命名空间的独立连接。"""
    return lambda: TestStorage(path)
