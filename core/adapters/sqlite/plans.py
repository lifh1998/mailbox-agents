"""计划快照仓库。与任务队列共用调用方事务，只有 Leader 写快照。"""

import sqlite3

from agentscope.message import HintBlock

from core.agents.messages import letter_text
from core.domain.artifacts import without_attachments
from core.domain.outcomes import Resolution
from core.domain.plan import Plan, ReportKind


class PlanRepository:
    def __init__(self, db: sqlite3.Connection):
        self._db = db
        db.execute("""
            CREATE TABLE IF NOT EXISTS execution_plans (
                root_job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                snapshot TEXT NOT NULL
            )
        """)

    def get(self, root_id: str) -> Plan | None:
        row = self._db.execute(
            "SELECT snapshot FROM execution_plans WHERE root_job_id = ?", (root_id,),
        ).fetchone()
        return Plan.model_validate_json(row[0]) if row else None

    def save(self, root_id: str, plan: Plan) -> None:
        self._db.execute(
            """INSERT INTO execution_plans VALUES (?, ?)
               ON CONFLICT(root_job_id) DO UPDATE SET snapshot = excluded.snapshot""",
            (root_id, plan.model_dump_json()),
        )

    def receive(
        self, root_id: str, seq: int, step_id: str, kind: ReportKind, resolution: Resolution | None = None,
        *, attachments: list[str] | None = None,
    ) -> None:
        """与绑定输入共用事务。只有未确认的来信可以推进一次计划。"""
        plan = self.get(root_id)
        row = self._db.execute(
            "SELECT payload FROM inbox WHERE root_job_id = ? AND seq = ? AND acked = 0", (root_id, seq),
        ).fetchone()
        if plan is None or not row:
            raise ValueError("未找到计划或对应的未读回信。")
        text = letter_text(HintBlock.model_validate_json(row[0]))
        if attachments:
            text = without_attachments(text)
        plan.receive(step_id, kind, text, resolution=resolution, attachments=attachments)
        self.save(root_id, plan)
