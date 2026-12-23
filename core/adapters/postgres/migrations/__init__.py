"""在团队独占事务内按序升级。拒绝未知版本、历史改写与缺号。"""

from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..database import Connection


def migrate(db: "Connection") -> None:
    if db.current is None:
        raise RuntimeError("数据库迁移必须在团队初始化事务内执行。")
    db.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            script TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    applied = db.execute("SELECT version, script, checksum FROM schema_migrations ORDER BY version").fetchall()
    scripts = sorted(Path(__file__).parent.glob("[0-9][0-9][0-9]_*.sql"))
    if not scripts or len(applied) > len(scripts):
        raise RuntimeError("数据库版本与本程序不兼容，请核对部署包。")
    for version, path in enumerate(scripts, 1):
        if int(path.name[:3]) != version:
            raise RuntimeError("迁移脚本编号必须连续且唯一。")
        source = path.read_text(encoding="utf-8")
        checksum = sha256(source.encode()).hexdigest()
        if version <= len(applied):
            row = applied[version - 1]
            if (row["version"], row["script"], row["checksum"]) != (version, path.name, checksum):
                raise RuntimeError(f"迁移历史不匹配，请核对 {path.name}。")
            continue
        db.execute(source)
        db.execute("INSERT INTO schema_migrations(version, script, checksum) VALUES (%s,%s,%s)",
                   (version, path.name, checksum))
