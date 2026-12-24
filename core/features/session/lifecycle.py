"""会话生命周期和事务提交后的通知顺序。"""

from dataclasses import dataclass

from core.contracts.jobs import Job
from core.contracts.sessions import TurnAccepted

from .ports import JobRuntime
from .subscriptions import SessionEvents


class SessionConflict(Exception):
    """请求与会话当前状态冲突。"""


def receipt(job: Job) -> TurnAccepted:
    return TurnAccepted(
        user_id=job.user_id, session_id=job.session_id,
        turn_id=job.turn_id, job_id=job.job_id, root_job_id=job.root_job_id,
    )


@dataclass(frozen=True)
class SessionLifecycle:
    runtime: JobRuntime
    events: SessionEvents

    async def shutdown(self) -> None:
        try:
            await self.runtime.shutdown()
        finally:
            await self.events.close()

    async def committed(self, job: Job) -> None:
        # 始终在数据库提交后等待，推送失败也要唤醒后台。
        try:
            await self.events.publish(job)
        finally:
            await self.runtime.notify()

    async def accept(self, job: Job) -> TurnAccepted:
        await self.committed(job)
        return receipt(job)
