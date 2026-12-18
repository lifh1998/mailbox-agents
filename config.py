"""集中管理路径与默认配置。

其他模块一律从这里取常量，避免路径推导逻辑散落在各处。
前端目录不在这里（归 api/static.py 的 WEB_DIR）——它不是运行配置，是装配细节。
"""

import os
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parent
# PowerShell SecureString 加密的百炼密钥文件，只有保存它的 Windows 帐号能解密
DASHSCOPE_SECRET = ROOT / ".demo-data" / "dashscope-key.xml"
# 默认 Team 使用独立数据库。历史学习业务数据库仍在原路径。
DEFAULT_DB = ROOT / ".demo-data" / "team.sqlite3"
# 默认模型；可用环境变量 DASHSCOPE_MODEL 覆盖
DEFAULT_MODEL = "qwen3.8-flash"


@dataclass(frozen=True)
class RuntimeSettings:
    bus: str = "memory"
    redis_url: str = "redis://127.0.0.1:6379/0"
    workers: int = 1

    def __post_init__(self) -> None:
        if self.bus not in {"memory", "redis"}:
            raise ValueError("TEAM_BUS 只支持 redis 或 memory。")
        if self.workers < 1:
            raise ValueError("worker 数须至少为 1。")
        if self.workers > 1 and self.bus == "memory":
            raise ValueError("多个 worker 需要使用 Redis 总线。请设置 TEAM_BUS=redis。")

    @classmethod
    def from_env(cls, workers: int | None = None) -> "RuntimeSettings":
        return cls(
            bus=os.getenv("TEAM_BUS", os.getenv("STUDY_BUS", cls.bus)),
            redis_url=os.getenv("TEAM_REDIS_URL", os.getenv("STUDY_REDIS_URL", cls.redis_url)),
            workers=workers if workers is not None else int(os.getenv(
                "TEAM_WORKERS", os.getenv("STUDY_WORKERS", os.getenv("WEB_CONCURRENCY", str(cls.workers))),
            )),
        )
