"""船厂示例的 ASGI 和命令行入口。"""

from app import create_app
from app.settings import RuntimeSettings
from shipyard.team import shipyard


def main() -> None:
    import argparse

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
    uvicorn.run(create_app(team=shipyard, settings=settings), host="127.0.0.1", port=args.port, workers=1)


if __name__ == "__main__":
    main()
else:
    app = create_app(team=shipyard)
