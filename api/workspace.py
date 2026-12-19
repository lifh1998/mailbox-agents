"""会话工作空间只读接口。文件名仅作下载提示，永远不参与宿主路径解析。"""

from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, Response

from core.domain.artifacts import ArtifactError

from .deps import SessionKey


def register_workspace(app: FastAPI) -> None:
    @app.get("/api/sessions/{session_id}/workspace")
    async def workspace(
        session_id: SessionKey, request: Request, response: Response,
        offset: int = Query(0, ge=0, lt=2**63), limit: int = Query(50, ge=1, le=100),
    ):
        response.headers["Cache-Control"] = "no-store"
        return request.app.state.services.workspace.page(session_id, offset, limit)

    @app.get("/api/sessions/{session_id}/workspace/{result_id}", response_class=Response)
    async def download(session_id: SessionKey, result_id: str, request: Request) -> Response:
        try:
            name, text = await request.app.state.services.workspace.download(session_id, result_id)
        except ArtifactError:
            raise HTTPException(404, "文件不可用。") from None
        return Response(text, media_type="application/octet-stream", headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            "X-Content-Type-Options": "nosniff",
        })
