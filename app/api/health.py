"""进程存活与业务就绪分开探测，不暴露连接信息或异常详情。"""

import asyncio
import logging

from fastapi import FastAPI, Request, Response

from .deps import get_services

logger = logging.getLogger(__name__)


def register_health(app: FastAPI) -> None:
    @app.get("/health/live", include_in_schema=False)
    async def live() -> dict:
        return {"status": "alive"}

    @app.get("/health/ready", include_in_schema=False)
    async def ready(request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            async with asyncio.timeout(2):
                if await get_services(request).ready():
                    return {"status": "ready"}
        except Exception as exc:
            logger.warning("就绪探测失败 (%s)", type(exc).__name__)
        response.status_code = 503
        return {"status": "unavailable"}
