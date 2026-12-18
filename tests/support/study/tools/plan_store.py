"""学习计划业务存储，与任务存储共用 SQLite 事务。"""

import sqlite3
from pathlib import Path

from core.adapters.sqlite import SQLiteStorage
from core.domain.jobs import Job


class StudyStore(SQLiteStorage):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        with self.transaction():
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS study_plans (
                    id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    reply_id TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    UNIQUE (session_id, reply_id)
                )
            """)
            # 旧版本已经发出的最终回信是恢复凭据。
            self._db.execute("""
                UPDATE jobs SET effect_committed = 1
                WHERE kind = 'inbox' AND status = 'running' AND effect_committed = 0
                AND EXISTS (SELECT 1 FROM inbox WHERE source_job_id = jobs.job_id
                            AND operation_key = 'report:' || jobs.job_id)
            """)

    def save_plan(self, session_id: str, reply_id: str, plan: str, job: Job | None = None) -> None:
        def write(db: sqlite3.Connection) -> None:
            db.execute(
                """INSERT INTO study_plans (session_id, reply_id, plan) VALUES (?, ?, ?)
                ON CONFLICT(session_id, reply_id) DO NOTHING""",
                (session_id, reply_id, plan),
            )

        self.commit_effect(job, write)

    def latest_plan(self, session_id: str) -> str | None:
        row = self._db.execute(
            "SELECT plan FROM study_plans WHERE session_id = ? ORDER BY id DESC LIMIT 1", (session_id,)
        ).fetchone()
        return row[0] if row else None
