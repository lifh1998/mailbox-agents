"""挂载宿主提供的静态资源目录与首页。"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


def mount_static(app: FastAPI, directory: Path) -> None:
    app.mount("/static", StaticFiles(directory=directory), name="static")

    @app.get("/", include_in_schema=False)
    async def home():
        return FileResponse(directory / "index.html")
