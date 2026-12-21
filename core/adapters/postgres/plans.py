"""计划快照仓库。与任务队列共用调用方事务，只有 Leader 写快照。"""

from agentscope.message import HintBlock

from core.agents.messages import letter_text
from core.domain.artifacts import without_attachments
from core.domain.outcomes import Resolution
from core.domain.plan import Plan, ReportKind

from .database import Connection
from .roles import RoleRepository


class PlanRepository:
    def __init__(self, db: Connection, roles: RoleRepository):
        self._db = db
        self._roles = roles
        db.execute("""
            CREATE TABLE IF NOT EXISTS execution_plans (
                root_job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                snapshot TEXT NOT NULL
            )
        """)

    def get(self, root_id: str) -> Plan | None:
        row = self._db.execute(
            "SELECT snapshot FROM execution_plans WHERE root_job_id = %s", (root_id,),
        ).fetchone()
        if row is None:
            return None
        plan = Plan.model_validate_json(row["snapshot"])
        # 保留原始快照。调度和展示都从同一份当前名册解析旧的步骤收件人。
        for step in plan.steps:
            step.agent = self._roles.display(step.agent)
        return plan

    def save(self, root_id: str, plan: Plan) -> None:
        # 计划可能在改名后才派发。持久副本只记不变的收件地址，调用方继续使用显示名。
        steps = [step.model_copy(update={"agent": self._roles.address(step.agent)}) for step in plan.steps]
        snapshot = plan.model_copy(update={"steps": steps})
        self._db.execute(
            """INSERT INTO execution_plans VALUES (%s, %s)
               ON CONFLICT(root_job_id) DO UPDATE SET snapshot = excluded.snapshot""",
            (root_id, snapshot.model_dump_json()),
        )

    def receive(
        self, root_id: str, seq: int, step_id: str, kind: ReportKind, resolution: Resolution | None = None,
        *, attachments: list[str] | None = None,
    ) -> None:
        """与绑定输入共用事务。只有未确认的来信可以推进一次计划。"""
        plan = self.get(root_id)
        row = self._db.execute(
            "SELECT payload FROM inbox WHERE root_job_id = %s AND seq = %s AND acked = FALSE", (root_id, seq),
        ).fetchone()
        if plan is None or not row:
            raise ValueError("未找到计划或对应的未读回信。")
        text = letter_text(HintBlock.model_validate_json(row["payload"]))
        if attachments:
            text = without_attachments(text)
        plan.receive(step_id, kind, text, resolution=resolution, attachments=attachments)
        self.save(root_id, plan)
