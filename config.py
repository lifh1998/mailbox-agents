"""集中管理路径与默认配置。

其他模块一律从这里取常量，避免路径推导逻辑散落在各处。
前端目录不在这里（归 api/static.py 的 WEB_DIR）——它不是运行配置，是装配细节。
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from core.domain.artifacts import (
    DEFAULT_INLINE_BYTES,
    DEFAULT_MAX_BYTES,
    DEFAULT_READ_LIMIT,
    DEFAULT_TTL_SECONDS,
    ArtifactQuota,
)
from core.domain.memory import Memory

ROOT = Path(__file__).resolve().parent
# PowerShell SecureString 加密的百炼密钥文件，只有保存它的 Windows 帐号能解密
DASHSCOPE_SECRET = ROOT / ".demo-data" / "dashscope-key.xml"
# 默认模型；可用环境变量 DASHSCOPE_MODEL 覆盖
DEFAULT_MODEL = "qwen3.8-flash"


@dataclass(frozen=True)
class ArtifactSettings:
    """存储位置由宿主指定，所有 Agent 只看到结果标识。"""

    directory: Path | None = None
    inline_bytes: int = DEFAULT_INLINE_BYTES
    max_bytes: int = DEFAULT_MAX_BYTES
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    read_limit: int = DEFAULT_READ_LIMIT
    quota: ArtifactQuota = ArtifactQuota()

    def __post_init__(self) -> None:
        if min(self.inline_bytes, self.max_bytes, self.ttl_seconds, self.read_limit) <= 0:
            raise ValueError("结果阈值、容量、保留时间和读取次数必须为正数。")
        if self.inline_bytes > self.max_bytes:
            raise ValueError("工具结果保留阈值不能大于单份结果存储上限。")

    @classmethod
    def from_env(cls) -> "ArtifactSettings":
        directory = os.getenv("TEAM_ARTIFACT_DIR", "").strip()
        return cls(
            directory=Path(directory).expanduser() if directory else None,
            inline_bytes=int(os.getenv("TEAM_ARTIFACT_INLINE_BYTES", cls.inline_bytes)),
            max_bytes=int(os.getenv("TEAM_ARTIFACT_MAX_BYTES", cls.max_bytes)),
            ttl_seconds=int(os.getenv("TEAM_ARTIFACT_TTL_SECONDS", cls.ttl_seconds)),
            read_limit=int(os.getenv("TEAM_ARTIFACT_READ_LIMIT", cls.read_limit)),
            quota=ArtifactQuota(
                max_bytes=int(os.getenv("TEAM_USER_QUOTA_BYTES", cls.quota.max_bytes)),
                high_watermark=float(os.getenv("TEAM_QUOTA_HIGH", cls.quota.high_watermark)),
                low_watermark=float(os.getenv("TEAM_QUOTA_LOW", cls.quota.low_watermark)),
            ),
        )


@dataclass(frozen=True)
class SandboxSettings:
    backend: str = "auto"
    timeout_seconds: float = 10.0
    memory_bytes: int = 256 * 1024 * 1024
    input_bytes: int = 16 * 1024 * 1024
    output_bytes: int = 1024 * 1024
    concurrency: int = 1
    roles: frozenset[str] | None = None
    queue_limit: int = 8
    queue_timeout: float = 30.0

    def __post_init__(self) -> None:
        if self.backend not in {"off", "auto", "wasi"}:
            raise ValueError("TEAM_SANDBOX 只支持 off、auto、wasi。")

    @classmethod
    def from_env(cls) -> "SandboxSettings":
        roles = os.getenv("TEAM_PYTHON_ROLES")
        return cls(
            backend=os.getenv("TEAM_SANDBOX", cls.backend),
            timeout_seconds=float(os.getenv("TEAM_PYTHON_TIMEOUT", cls.timeout_seconds)),
            memory_bytes=int(os.getenv("TEAM_PYTHON_MEMORY_BYTES", cls.memory_bytes)),
            input_bytes=int(os.getenv("TEAM_PYTHON_INPUT_BYTES", cls.input_bytes)),
            output_bytes=int(os.getenv("TEAM_PYTHON_OUTPUT_BYTES", cls.output_bytes)),
            concurrency=int(os.getenv("TEAM_PYTHON_CONCURRENCY", cls.concurrency)),
            queue_limit=int(os.getenv("TEAM_PYTHON_QUEUE_LIMIT", cls.queue_limit)),
            queue_timeout=float(os.getenv("TEAM_PYTHON_QUEUE_TIMEOUT", cls.queue_timeout)),
            roles=None if roles is None else frozenset(r.strip() for r in roles.split(",") if r.strip()),
        )


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "on"}:
        return True
    if value in {"0", "false", "off"}:
        return False
    raise ValueError(f"{name} 请使用 on 或 off。")


def _memory_from_env() -> Memory | None:
    if not _flag("TEAM_MEMORY", False):
        return None
    return Memory(
        auto_extract=_flag("TEAM_MEMORY_AUTO_EXTRACT", Memory.auto_extract),
        auto_recall=_flag("TEAM_MEMORY_AUTO_RECALL", Memory.auto_recall),
        enable_tools=_flag("TEAM_MEMORY_TOOLS", Memory.enable_tools),
        top_k=int(os.getenv("TEAM_MEMORY_TOP_K", Memory.top_k)),
        token_budget=int(os.getenv("TEAM_MEMORY_TOKEN_BUDGET", Memory.token_budget)),
        episode_days=int(os.getenv("TEAM_MEMORY_EPISODE_DAYS", Memory.episode_days)),
        temporary_days=int(os.getenv("TEAM_MEMORY_TEMPORARY_DAYS", Memory.temporary_days)),
    )


@dataclass(frozen=True)
class RuntimeSettings:
    bus: str = "memory"
    redis_url: str = field(default="redis://127.0.0.1:6379/0", repr=False)
    workers: int = 1
    artifacts: ArtifactSettings = ArtifactSettings()
    sandbox: SandboxSettings = SandboxSettings()
    memory: Memory | None = None
    database_url: str = field(default="", repr=False)
    database_schema: str = "mailbox"
    namespace: str | None = None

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
            database_url=os.getenv("TEAM_DATABASE_URL", ""),
            database_schema=os.getenv("TEAM_DATABASE_SCHEMA", "mailbox"),
            namespace=os.getenv("TEAM_NAMESPACE") or None,
            artifacts=ArtifactSettings.from_env(),
            sandbox=SandboxSettings.from_env(),
            memory=_memory_from_env(),
            bus=os.getenv("TEAM_BUS", os.getenv("STUDY_BUS", cls.bus)),
            redis_url=os.getenv("TEAM_REDIS_URL", os.getenv("STUDY_REDIS_URL", cls.redis_url)),
            workers=workers if workers is not None else int(os.getenv(
                "TEAM_WORKERS", os.getenv("STUDY_WORKERS", os.getenv("WEB_CONCURRENCY", str(cls.workers))),
            )),
        )
