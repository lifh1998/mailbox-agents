"""按会话限定任务的读取、历史访问和取消。"""

from dataclasses import dataclass

from core.domain.jobs import Job
from core.ports.session import ConversationStore
from core.ports.work import conversation_transaction, run_storage
from core.schemas import ExecutionEvent, JobView

from .lifecycle import SessionLifecycle
from .queries import SessionQueries


@dataclass(frozen=True)
class TaskManager:
    store: ConversationStore
    queries: SessionQueries
    lifecycle: SessionLifecycle

    def get(self, conversation: str, job_id: str) -> JobView | None:
        return self.queries.get_job(conversation, job_id)

    def list_jobs(self, conversation: str) -> list[JobView]:
        return self.queries.list_jobs(conversation)

    def history(
        self, conversation: str, root_id: str, after: int = 0, limit: int = 100,
    ) -> list[ExecutionEvent] | None:
        if after < 0 or limit < 1:
            raise ValueError("事件游标必须非负，读取条数必须为正。")
        return self.queries.job_events(conversation, root_id, after, limit)

    async def cancel(self, conversation: str, job_id: str) -> JobView | None:
        job = await run_storage(self.store, self._cancel, conversation, job_id)
        if job is None:
            return None
        self.lifecycle.runtime.request_stop()
        await self.lifecycle.committed(job)
        return await run_storage(self.store, self.get, conversation, job_id)

    def _cancel(self, conversation: str, job_id: str) -> Job | None:
        with conversation_transaction(self.store, conversation):
            job = self.store.get_job(job_id)
            if job is None or job.conversation_id != conversation:
                return None
            self.store.cancel_job(job)
            return job
