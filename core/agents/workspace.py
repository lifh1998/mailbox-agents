"""每次工具执行绑定已领取的工作项，隔离模型参数与宿主文件、身份及运行时。"""

import asyncio
from dataclasses import dataclass

from core.domain.artifacts import (
    MAX_ATTACHMENTS,
    Artifact,
    ArtifactError,
    ArtifactKind,
    ArtifactScope,
    is_artifact_id,
    validate_name,
)
from core.domain.disclosure import public_document
from core.domain.jobs import Job
from core.ports.artifacts import ArtifactStore
from core.ports.sandbox import Sandbox, SandboxError, SandboxExecutor, SandboxResult

from .tools.results import describe

LIST_FILES = "list_files"
WRITE_FILE = "write_file"
EXECUTE_PYTHON = "execute_python"
SHARE_FILE = "share_file"
PIN_FILE = "pin_file"

APPROVAL_ACTIONS = {
    SHARE_FILE: "将原文件共享到当前会话或同一用户的所有会话。正式交付文件将长期保留。",
    PIN_FILE: "收藏或取消收藏当前角色拥有的文件。取消收藏后可能被回收。",
}
WORKSPACE_TOOLS = frozenset({LIST_FILES, WRITE_FILE, EXECUTE_PYTHON, *APPROVAL_ACTIONS})
FILE_PREVIEW = "workspace.approval"
MAX_CODE_CHARS = 16000
MAX_INLINE_OUTPUT = 1600


@dataclass(frozen=True)
class Workspace:
    """应用注入的能力。None 表示不提供计算后端。空角色集合禁止所有角色计算。"""

    sandbox: Sandbox | None = None
    python_roles: frozenset[str] | None = None
    input_bytes: int = 16 * 1024 * 1024

    def __post_init__(self) -> None:
        if type(self.input_bytes) is not int or self.input_bytes <= 0:
            raise ValueError("计算输入上限必须为正整数。")

    def for_role(self, role_id: str) -> "Workspace":
        if self.python_roles is None or role_id in self.python_roles:
            return self
        return Workspace()


@dataclass(frozen=True)
class Invocation:
    """由 SDK 提供，模型不能选择结果归属或覆盖另一次调用的原件。"""

    reply_id: str
    call_id: str
    tool: str
    arguments: str


def _private_scope(value: str) -> ArtifactScope:
    scope = ArtifactScope.parse(value)
    if scope not in (ArtifactScope.TASK, ArtifactScope.AGENT):
        raise ArtifactError("新文件仅允许 task 或 agent 作用域。")
    return scope


class WorkspaceSession:
    def __init__(self, policy: Workspace, store: ArtifactStore, job: Job):
        self.policy = policy
        self.store = store
        self.job = job

    def directory(self, offset: int, limit: int) -> dict:
        if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= 12:
            raise ArtifactError("offset 应为非负整数，limit 为 1 到 12。")
        items = self.store.visible(self.job, limit + 1, offset)
        usage = self.store.usage(self.job)
        return {
            "files": [describe(f) for f in items[:limit]],
            "next_offset": offset + limit if len(items) > limit else None,
            "used_bytes": usage.used_bytes, "max_bytes": usage.max_bytes,
            "protected_bytes": usage.protected_bytes,
        }

    async def create(
        self, call: Invocation, name: str, text: str, scope: str, sources: tuple[str, ...] = (),
    ) -> Artifact:
        """工具只能新建私有产物。提升作用域必须单独走人工审批。"""
        scope = _private_scope(scope)
        if not isinstance(text, str) or not text:
            raise ArtifactError("文件内容不能为空。")
        return await self.store.save(
            self.job, call.reply_id, call.call_id, call.tool, text, name=validate_name(name),
            scope=scope, kind=ArtifactKind.INTERMEDIATE, sources=sources,
        )

    @staticmethod
    def _references(files: dict[str, str]) -> dict[str, str]:
        """排队前只保留有界的别名与结果 ID，等取得名额后再验证当前权限。"""
        if not isinstance(files, dict) or len(files) > MAX_ATTACHMENTS:
            raise ArtifactError(f"每次最多加载 {MAX_ATTACHMENTS} 个输入文件。")
        for alias, ref in files.items():
            if validate_name(alias) != alias:
                raise ArtifactError("请去除输入文件别名首尾的空白。")
            if not is_artifact_id(ref):
                raise ArtifactError("输入文件标识无效。")
        return dict(files)

    async def _calculate(
        self, execute: SandboxExecutor, code: str, files: dict[str, str],
    ) -> tuple[SandboxResult, bool]:
        """仅在持有名额时加载原文副本。扣次同时复核任务租约，排队失败不消耗读取额度。"""
        self.store.charge(self.job, self.store.read_limit)
        remaining = self.policy.input_bytes
        texts = {}
        temporary = False
        for alias, ref in files.items():
            info = self.store.get(self.job, ref)
            remaining -= info.size_bytes
            if remaining < 0:
                raise ArtifactError("本次计算的输入过大，请先筛选或分组。")
            temporary |= info.scope == ArtifactScope.TASK
            raw = await self.store.aread(self.job, ref)
            document = await asyncio.to_thread(public_document, raw)
            texts[alias] = document.text
        return await execute(code, texts), temporary

    async def execute(
        self, call: Invocation, code: str, files: dict[str, str], output_name: str, scope: str,
    ) -> dict:
        if self.policy.sandbox is None:
            raise SandboxError("当前角色没有可用的隔离计算后端。")
        if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE_CHARS:
            raise SandboxError(f"代码必须为 1 至 {MAX_CODE_CHARS} 个字符。")
        output_name = validate_name(output_name)
        scope = _private_scope(scope)
        files = self._references(files)
        async with self.policy.sandbox.reserve() as execute:
            result, temporary = await self._calculate(execute, code, files)
        stdout = (await asyncio.to_thread(public_document, result.stdout)).text
        response = {"stdout": stdout[:MAX_INLINE_OUTPUT], "truncated": len(stdout) > MAX_INLINE_OUTPUT}
        text = result.output
        if text is None and response["truncated"]:
            text = stdout
        if text is not None:
            output = await self.create(
                call, output_name, text, ArtifactScope.TASK if temporary else scope,
                tuple(dict.fromkeys(files.values())),
            )
            response["file"] = describe(output)
        return response
