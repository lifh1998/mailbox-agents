"""交互仓库。所有写入加入工作存储的短事务，不在此处调度任务。"""

import json
from uuid import uuid4

from psycopg import IntegrityError

from core.contracts.interactions import WAITING, Interaction, InteractionKind, Pause
from core.contracts.jobs import Job, JobConflict

from ..database import Connection


class InteractionRepository:
    def __init__(self, db: Connection):
        self._db = db

    def _select(self, where: str, *args) -> list[Interaction]:
        rows = self._db.execute(f"SELECT * FROM interactions WHERE {where} ORDER BY ordinal", args)
        return [Interaction(
            job_id=row["job_id"], status=row["status"], turn_id=row["turn_id"],
            paused_turn_id=row["paused_turn_id"],
            effect_started=row["effect_started_at"] is not None, effect_committed=row["effect_committed_at"] is not None,
            effect_output=row["effect_output"],
            pause=Pause(row["kind"], row["reply_id"], row["tool_call_id"], **json.loads(row["request_json"])),
            response=json.loads(row["response_json"]) if row["response_json"] else None,
        ) for row in rows]

    def for_job(self, job_id: str) -> list[Interaction]:
        return self._select("job_id = %s", job_id)

    def by_turn(self, turn_id: str) -> Interaction | None:
        return next(iter(self._select("turn_id = %s", turn_id)), None)

    def previous(self, conversation: str, kind: InteractionKind, reply_id: str,
                 call_id: str | None, request_id: str | None, payload: dict) -> Interaction | None:
        if request_id:
            found = self._select("conversation_id = %s AND kind = %s AND request_id = %s",
                                 conversation, kind, request_id)
            if found:
                found[0].validate_replay(reply_id, call_id, payload)
                return found[0]
        calls = self._select("conversation_id = %s AND kind = %s AND reply_id = %s", conversation, kind, reply_id)
        if not call_id and len(calls) > 1:
            raise JobConflict("本轮已有多次审批，需要指定当前工具调用。请刷新页面。")
        for item in calls:
            if call_id and item.pause.tool_call_id != call_id:
                continue
            if item.status == "resolved":
                item.validate_replay(reply_id, call_id, payload)
                return item
        return None

    def park(self, job: Job, pause: Pause) -> None:
        request = json.dumps({"name": pause.name, "arguments": pause.arguments}, ensure_ascii=False)
        try:
            self._db.execute(
                """INSERT INTO interactions (job_id, conversation_id, kind, reply_id, tool_call_id,
                   request_json, paused_turn_id) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (job.job_id, job.conversation_id, pause.kind, pause.reply_id, pause.tool_call_id,
                 request, job.turn_id),
            )
        except IntegrityError as exc:
            raise JobConflict("该工具调用已有交互，不能重复挂起。") from exc

    def resolve(self, job: Job, pause: Pause, response: dict, request_id: str | None) -> None:
        pending = self._select("job_id = %s AND status = 'pending'", job.job_id)
        if not pending:
            # 旧数据库只有暂停快照，在第一次接受输入时补登记。
            self.park(job, pause)
        elif pending[0].pause != pause or pending[0].paused_turn_id != job.turn_id:
            raise JobConflict("工具或参数已变更，请刷新会话。")
        turn_id = uuid4().hex
        result = self._db.execute(
            """UPDATE jobs SET status = 'queued', resume_kind = %s, turn_id = %s, attempts = 0,
                      effect_committed = FALSE, last_error = NULL
               WHERE job_id = %s AND turn_id = %s AND reply_id = %s AND status = %s AND cancel_requested = FALSE""",
            (pause.kind, turn_id, job.job_id, job.turn_id, pause.reply_id, WAITING[pause.kind]),
        )
        if result.rowcount != 1:
            raise JobConflict("该交互已失效，请刷新会话。")
        self._db.execute(
            """UPDATE interactions SET status = 'resolved', response_json = %s, request_id = %s,
                      turn_id = %s, resolved_at = CURRENT_TIMESTAMP WHERE job_id = %s AND status = 'pending'""",
            (json.dumps(response, ensure_ascii=False), request_id, turn_id, job.job_id),
        )

    def begin_external(self, job: Job) -> bool:
        """无事务回执的外部调用只能开始一次。结果未知时交由人工核对。"""
        return self._db.execute(
            """UPDATE interactions SET effect_started_at = CURRENT_TIMESTAMP
               WHERE job_id = %s AND turn_id = %s AND kind = 'approval' AND status = 'resolved'
               AND response_json::jsonb -> 'approved' = 'true'::jsonb
               AND effect_started_at IS NULL AND effect_committed_at IS NULL""",
            (job.job_id, job.turn_id),
        ).rowcount == 1

    def commit_local(self, job: Job) -> None:
        changed = self._db.execute(
            """UPDATE interactions SET effect_committed_at = CURRENT_TIMESTAMP
               WHERE job_id = %s AND turn_id = %s AND kind = 'approval' AND status = 'resolved'
               AND response_json::jsonb -> 'approved' = 'true'::jsonb
               AND effect_started_at IS NULL AND effect_committed_at IS NULL""",
            (job.job_id, job.turn_id),
        )
        if changed.rowcount != 1:
            raise JobConflict("该调用未获批准或已提交。")

    def save_output(self, job: Job, output: str) -> None:
        """只存放本地操作的简短回执，与变更一起提交，供 SDK 检查点缺失时恢复。"""
        changed = self._db.execute(
            """UPDATE interactions SET effect_output = %s WHERE job_id = %s AND turn_id = %s
               AND effect_committed_at IS NOT NULL AND effect_output IS NULL""",
            (output, job.job_id, job.turn_id),
        )
        if changed.rowcount != 1:
            raise JobConflict("无法关联本次审批回执。")

    def cancel(self, job_id: str) -> None:
        self._db.execute(
            """UPDATE interactions SET status = 'cancelled', resolved_at = CURRENT_TIMESTAMP
               WHERE job_id = %s AND status = 'pending'""", (job_id,),
        )
