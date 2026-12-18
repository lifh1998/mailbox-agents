"""启动本地 FastAPI 应用。"""

import argparse
import os
from pathlib import Path

from api import create_app
from config import DEFAULT_DB, RuntimeSettings
from shipyard.team import shipyard

app = create_app(
    db_path=Path(os.getenv("TEAM_DB", DEFAULT_DB.with_name("shipyard.sqlite3"))),
    team=shipyard,
)


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="启动 Agent 会话服务")
    parser.add_argument("--workers", type=int)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        settings = RuntimeSettings.from_env(args.workers)
    except ValueError as exc:
        parser.error(str(exc))
    if settings.workers != 1:
        parser.error("船厂示例使用进程内库存，请使用单个 worker。")
    os.environ["TEAM_WORKERS"] = str(settings.workers)
    uvicorn.run("main:app", host="127.0.0.1", port=args.port, workers=settings.workers)
