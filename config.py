"""集中管理路径与默认配置。

其他模块一律从这里取常量，避免路径推导逻辑散落在各处。
前端目录不在这里（归 api/static.py 的 WEB_DIR）——它不是运行配置，是装配细节。
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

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
        detect_conflicts=_flag("TEAM_MEMORY_CONFLICTS", Memory.detect_conflicts),
        history=_flag("TEAM_MEMORY_HISTORY", Memory.history),
        history_days=int(os.getenv("TEAM_MEMORY_HISTORY_DAYS", Memory.history_days)),
        history_backfill=_flag("TEAM_MEMORY_HISTORY_BACKFILL", Memory.history_backfill),
    )


@dataclass(frozen=True)
class MilvusSettings:
    """只在明确开启语义索引时解析，不改变基础记忆开关。"""

    uri: str = field(default=str(ROOT / ".demo-data" / "memory.db"), repr=False)
    token: str = field(default="", repr=False)
    embedding_model: str = "qwen3.7-text-embedding-flash"
    dimension: int = 512
    min_score: float = 0.55
    timeout: float = 2.0
    rebuild: bool = False

    @property
    def local(self) -> bool:
        return "://" not in self.uri

    def __post_init__(self) -> None:
        dimensions = {
            "qwen3.7-text-embedding-flash": (256, 512, 768, 1024),
            "text-embedding-v4": (64, 128, 256, 512, 768, 1024, 1536, 2048),
        }
        if self.embedding_model not in dimensions:
            raise ValueError("不支持的 TEAM_EMBEDDING_MODEL，请检查长期记忆配置。")
        if self.dimension not in dimensions[self.embedding_model]:
            raise ValueError(f"{self.embedding_model} 不支持指定的向量维度。")
        if not 0 <= self.min_score <= 1 or not 0 < self.timeout <= 30:
            raise ValueError("请检查记忆相似度阈值和超时。")
        if self.local:
            if not self.uri.endswith(".db") or self.token:
                raise ValueError("Milvus Lite 需要 .db 路径且无需 Token。")
        else:
            remote = urlsplit(self.uri)
            if (remote.scheme not in {"http", "https"} or not remote.hostname
                    or remote.username is not None or remote.query or remote.fragment):
                raise ValueError("请提供不带凭据和查询参数的 Milvus 服务 URI。")

    @classmethod
    def from_env(cls) -> "MilvusSettings | None":
        if not _flag("TEAM_MEMORY_MILVUS", False):
            return None
        uri = os.getenv("TEAM_MILVUS_URI", "").strip() or cls.uri
        return cls(
            uri=uri if "://" in uri else str(Path(uri).expanduser().resolve()),
            token=os.getenv("TEAM_MILVUS_TOKEN", "").strip(),
            embedding_model=os.getenv("TEAM_EMBEDDING_MODEL", "").strip() or cls.embedding_model,
            dimension=int(os.getenv("TEAM_MILVUS_DIMENSION", cls.dimension)),
            min_score=float(os.getenv("TEAM_MILVUS_MIN_SCORE", cls.min_score)),
            timeout=float(os.getenv("TEAM_MILVUS_TIMEOUT", cls.timeout)),
            rebuild=_flag("TEAM_MILVUS_REBUILD", False),
        )


def auth_file_from_env() -> Path | None:
    """空值沿用本地演示模式。非空路径必须能加载有效凭据。"""
    path = os.getenv("TEAM_AUTH_FILE", "")
    if path and not path.strip():
        raise ValueError("TEAM_AUTH_FILE 不能仅包含空白。")
    return Path(path.strip()).expanduser() if path else None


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
    milvus: MilvusSettings | None = None
    auth_file: Path | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.milvus:
            if self.memory is None:
                raise ValueError("请先启用 TEAM_MEMORY 再启用 TEAM_MEMORY_MILVUS。")
            if self.milvus.local and self.workers != 1:
                raise ValueError("Milvus Lite 仅用于单进程，多进程请连接 Milvus 服务。")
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
            milvus=MilvusSettings.from_env(),
            auth_file=auth_file_from_env(),
            bus=os.getenv("TEAM_BUS", os.getenv("STUDY_BUS", cls.bus)),
            redis_url=os.getenv("TEAM_REDIS_URL", os.getenv("STUDY_REDIS_URL", cls.redis_url)),
            workers=workers if workers is not None else int(os.getenv(
                "TEAM_WORKERS", os.getenv("STUDY_WORKERS", os.getenv("WEB_CONCURRENCY", str(cls.workers))),
            )),
        )
