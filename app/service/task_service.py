"""任务详情、执行日志和取消。对外统一处理不存在或不属于当前会话的任务。"""

from dataclasses import dataclass

from core.contracts.sessions import ExecutionEvent, JobView
from core.features.session.tasks import TaskManager


class TaskNotFound(LookupError):
    def __init__(self) -> None:
        super().__init__("找不到这个会话的任务。")


@dataclass(frozen=True)
class TaskService:
    tasks: TaskManager

    def list_jobs(self, session_id: str) -> list[JobView]:
        return self.tasks.list_jobs(session_id)

    def get_job(self, session_id: str, job_id: str) -> JobView:
        job = self.tasks.get(session_id, job_id)
        if job is None:
            raise TaskNotFound()
        return job

    async def cancel(self, session_id: str, job_id: str) -> JobView:
        job = await self.tasks.cancel(session_id, job_id)
        if job is None:
            raise TaskNotFound()
        return job

    def job_events(
        self, session_id: str, root_id: str, after: int = 0, limit: int = 100,
    ) -> list[ExecutionEvent]:
        events = self.tasks.history(session_id, root_id, after, limit)
        if events is None:
            raise TaskNotFound()
        return events
