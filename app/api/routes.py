"""HTTP 协议、冲突映射与 SSE 编码。资源由启动入口准备。"""

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from app.service import SessionConflict, TaskNotFound
from core.contracts.jobs import JobConflict
from core.contracts.sessions import (
    MESSAGE_LIMIT,
    Answer,
    Decision,
    ExecutionEvent,
    JobView,
    MessagePage,
    Question,
    SessionView,
    TurnAccepted,
)

from .deps import SSE_HEADERS, Chat, SessionKey, Subscriptions, Tasks, sse_frame


def register_routes(app: FastAPI) -> None:
    @app.exception_handler(SessionConflict)
    @app.exception_handler(JobConflict)
    async def session_conflict(request: Request, exc: Exception):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(TaskNotFound)
    async def task_not_found(request: Request, exc: TaskNotFound):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.get("/api/sessions/{session_id}")
    def get_session(
        session_id: SessionKey, service: Chat, limit: int = Query(MESSAGE_LIMIT, ge=1, le=100),
    ) -> SessionView:
        return service.get_session(session_id, limit)

    @app.get("/api/sessions/{session_id}/messages")
    def message_page(
        session_id: SessionKey, service: Chat,
        before: int | None = Query(None, ge=1, lt=2**63), limit: int = Query(MESSAGE_LIMIT, ge=1, le=100),
    ) -> MessagePage:
        return service.message_page(session_id, before, limit)

    @app.get("/api/team")
    async def team_profile(service: Chat):
        return service.team_profile()

    # 202 Accepted：受理即返回，执行在后台，前端靠 /stream 的 done 事件收尾
    @app.post("/api/sessions/{session_id}/messages", status_code=202)
    async def ask(session_id: SessionKey, body: Question, service: Chat) -> TurnAccepted:
        return await service.send_message(session_id, body)

    @app.post("/api/sessions/{session_id}/answer", status_code=202)
    async def answer(session_id: SessionKey, body: Answer, service: Chat) -> TurnAccepted:
        return await service.submit_answer(session_id, body)

    @app.post("/api/sessions/{session_id}/decision", status_code=202)
    async def decide(session_id: SessionKey, body: Decision, service: Chat) -> TurnAccepted:
        return await service.submit_approval(session_id, body)

    @app.get("/api/sessions/{session_id}/jobs")
    def list_jobs(session_id: SessionKey, service: Tasks) -> list[JobView]:
        return service.list_jobs(session_id)

    @app.get("/api/sessions/{session_id}/jobs/{job_id}/events")
    def job_events(
        session_id: SessionKey, job_id: str, service: Tasks,
        after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
    ) -> list[ExecutionEvent]:
        return service.job_events(session_id, job_id, after, limit)

    @app.get("/api/sessions/{session_id}/jobs/{job_id}")
    def get_job(session_id: SessionKey, job_id: str, service: Tasks) -> JobView:
        return service.get_job(session_id, job_id)

    @app.post("/api/sessions/{session_id}/jobs/{job_id}/cancel")
    async def cancel(session_id: SessionKey, job_id: str, service: Tasks, response: Response) -> JobView:
        job = await service.cancel(session_id, job_id)
        if job.status == "cancelling":
            response.status_code = 202
        return job

    @app.get("/api/sessions/{session_id}/stream")
    async def stream(session_id: SessionKey, request: Request, service: Subscriptions):
        """旧实例或过期游标先读取有界快照，再跟播实时事件。"""
        cursor = request.headers.get("last-event-id", "")

        body = service.stream(session_id, cursor, sse_frame)
        return StreamingResponse(body, media_type="text/event-stream", headers=SSE_HEADERS)
