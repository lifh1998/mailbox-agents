"""在同一写事务中核算容量和选择回收对象。这里只处理数据库记录。"""

from core.features.workspace.models import (
    Artifact,
    ArtifactKind,
    ArtifactQuota,
    ArtifactQuotaExceeded,
    ArtifactUsage,
)

from ..database import Connection
from .catalog import ACTIVE_ROOTS, HELD, PERMANENT

# 审批回执由内核独立留存，不参与用户空间的计量和回收。
_WORKSPACE = f"a.kind != '{ArtifactKind.EVIDENCE.value}'"

# 压力清理仅保护正在生产或被实际使用的文件。普通的目录浏览不会锁住全部历史结果。
_IN_USE = f"""(
    a.root_job_id IN ({ACTIVE_ROOTS}) OR EXISTS (
        SELECT 1 FROM artifact_refs AS f WHERE f.result_id = a.result_id AND f.root_job_id IN ({ACTIVE_ROOTS})
    )
)"""
_PROTECTED = f"({PERMANENT} OR {_IN_USE})"


class ArtifactRetention:
    def __init__(self, db: Connection, quota: ArtifactQuota):
        self._db = db
        self._quota = quota

    def usage(self, user_id: str) -> ArtifactUsage:
        usage = self._db.execute(
            f"""SELECT COALESCE(SUM(size_bytes), 0)::bigint AS used,
                       COALESCE(SUM(CASE WHEN {_PROTECTED} THEN size_bytes ELSE 0 END), 0)::bigint AS protected
                FROM artifacts AS a WHERE user_id = %s AND {_WORKSPACE}""", (user_id,),
        ).fetchone()
        return ArtifactUsage(usage["used"], self._quota.max_bytes, usage["protected"])

    def evidence_bytes(self, user_id: str) -> int:
        """供宿主独立核算凭据留存成本，不在用户目录中展示。"""
        return self._db.execute(
            "SELECT COALESCE(SUM(size_bytes), 0)::bigint AS bytes FROM artifacts WHERE user_id = %s AND kind = %s",
            (user_id, ArtifactKind.EVIDENCE.value),
        ).fetchone()["bytes"]

    def check_capacity(self, user_id: str, item: Artifact) -> None:
        """已知硬上限无法满足时，连临时文件也不会写。"""
        if item.kind != ArtifactKind.EVIDENCE:
            self._quota.bytes_to_free(self.usage(user_id), item.size_bytes)

    def reclaim_for(self, user_id: str, item: Artifact, now: float) -> list[str]:
        """在新文件发布的写事务中复核容量。保存回执不会触发用户文件回收。"""
        if item.kind == ArtifactKind.EVIDENCE:
            return []
        victims = self._pressure(user_id, item.size_bytes, now)
        self._retire(victims)
        return victims

    def _pressure(self, user_id: str, incoming: int, now: float) -> list[str]:
        """先规划、后删除。硬上限无法满足时不牺牲任何旧文件。"""
        usage = self.usage(user_id)
        target = self._quota.bytes_to_free(usage, incoming)
        if not target:
            return []
        candidates = self._db.execute(
            f"""SELECT a.result_id, a.size_bytes
                FROM artifacts AS a WHERE a.user_id = %s AND {_WORKSPACE} AND NOT {_PROTECTED}
                ORDER BY CASE WHEN a.expires_at <= %s THEN 0 WHEN a.scope = 'task' THEN 1
                              WHEN a.kind = 'intermediate' THEN 2 ELSE 3 END,
                         GREATEST(a.created_at, a.accessed_at), a.ordinal""",
            (user_id, now),
        )
        victims = []
        released = 0
        for item in candidates:
            victims.append(item["result_id"])
            released += item["size_bytes"]
            if released >= target:
                break
        if incoming and usage.used_bytes + incoming - released > self._quota.max_bytes:
            raise ArtifactQuotaExceeded("用户存储额度不足，无法为新文件腾出空间。")
        return victims

    def sweep(self, now: float) -> set[str]:
        """任务结束即失去临时空间访问权。已超水位的用户单独回收，不挤占其他用户空间。"""
        self._db.execute(f"DELETE FROM artifact_refs WHERE root_job_id NOT IN ({ACTIVE_ROOTS})")
        expired = {r["result_id"] for r in self._db.execute(
            f"""SELECT a.result_id FROM artifacts AS a WHERE {_WORKSPACE} AND NOT {PERMANENT}
                AND ((a.scope = 'task' AND a.root_job_id NOT IN ({ACTIVE_ROOTS}))
                     OR (a.expires_at <= %s AND NOT {HELD}))""", (now,),
        )}
        self._retire(expired)
        users = [r["user_id"] for r in self._db.execute(
            f"SELECT user_id FROM artifacts AS a WHERE {_WORKSPACE} GROUP BY user_id HAVING SUM(size_bytes) >= %s",
            (self._quota.max_bytes * self._quota.high_watermark,),
        )]
        pressure = {key for user in users for key in self._pressure(user, 0, now)}
        self._retire(pressure)
        return expired | pressure

    def _retire(self, ids: list[str] | set[str]) -> None:
        if ids:
            for table in ("artifact_mail", "artifact_refs", "artifacts"):
                self._db.execute(f"DELETE FROM {table} WHERE result_id = ANY(%s)", (list(ids),))
