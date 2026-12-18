"""前端装配：静态资源目录与首页。

目录随本文件定位（api/ 的上一级）——移包时 parents 的下标要跟着核，
推导写在这一处，config.py 不再管前端路径。
"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# 前端静态资源目录，挂载到 /static
WEB_DIR = Path(__file__).resolve().parents[1] / "web"


def mount_static(app: FastAPI) -> None:
    """/static 挂目录，根路径返回首页。"""
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def home():
        return FileResponse(WEB_DIR / "index.html")
