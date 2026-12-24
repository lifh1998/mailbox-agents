"""仅将模型代码交给独立、无宿主挂载的 WASI Python 实例。"""

import asyncio
import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import metadata, util

from core.features.workspace.sandbox import Sandbox, SandboxError, SandboxExecutor, SandboxResult

_VERSIONS = {"wasi-python": "0.1.8", "wasmtime": "51.0.0"}
_MAX_CODE_BYTES = 32768
_MARKER = b"\x1eMAILBOX_OUTPUT:"
_PUBLIC_ERRORS = frozenset({
    b"SyntaxError", b"IndentationError", b"ValueError", b"TypeError", b"ImportError", b"ModuleNotFoundError",
    b"MemoryError", b"IndexError", b"KeyError", b"NameError", b"AttributeError", b"ZeroDivisionError",
    b"FileNotFoundError", b"PermissionError",
})

# 这段引导代码只在来宾解释器内执行。stdin 提供副本，stderr 的标记行传递一份文本产物。
# 产物与 stdout 同样属于不可信数据，绝不能把它解释成宿主调用、文件名或授权。
_PRELUDE = r'''
import json as _json, sys as _sys
inputs = _json.loads(_sys.stdin.buffer.read())
_submitted = False

def emit(value):
    global _submitted
    if _submitted:
        raise ValueError("emit accepts one result")
    text = value if isinstance(value, str) else _json.dumps(value, ensure_ascii=False, allow_nan=False)
    _sys.stderr.buffer.write(b"\n\x1eMAILBOX_OUTPUT:" + _json.dumps(text, ensure_ascii=False).encode("utf-8") + b"\n")
    _submitted = True

'''


class WasiSandbox(Sandbox):
    """复用编译后的 WASM 模块。每次调用使用新实例，实例之间无共享的变量或文件。"""

    def __init__(
        self, *, timeout_seconds: float = 10.0, memory_bytes: int = 256 * 1024 * 1024,
        output_bytes: int = 1024 * 1024, max_concurrency: int = 1, input_bytes: int = 16 * 1024 * 1024,
        queue_limit: int = 8, queue_timeout: float = 30.0,
    ) -> None:
        if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("沙箱执行时限必须是有限正数。")
        if any(type(n) is not int or n <= 0 for n in (memory_bytes, output_bytes, max_concurrency, input_bytes)):
            raise ValueError("沙箱内存、输入、输出和并发上限必须为正整数。")
        if type(queue_limit) is not int or queue_limit < 0:
            raise ValueError("沙箱等待队列长度必须为非负整数。")
        if type(queue_timeout) not in (int, float) or not math.isfinite(queue_timeout) or queue_timeout <= 0:
            raise ValueError("沙箱排队时限必须是有限正数。")
        self._timeout = timeout_seconds
        self._memory = memory_bytes
        self._input = input_bytes
        self._output = output_bytes
        self._slots = asyncio.BoundedSemaphore(max_concurrency)
        self._queue_limit = queue_limit
        self._queue_timeout = queue_timeout
        self._waiting = 0

    @staticmethod
    def available() -> bool:
        """未安装约定版本时禁用。运行时加载错误也必须拒绝执行。"""
        try:
            return all(util.find_spec(name.replace("-", "_")) and metadata.version(name) == version
                       for name, version in _VERSIONS.items())
        except (ImportError, ValueError, OSError):
            return False

    def _encode(self, code: str, inputs: dict[str, str]) -> bytes:
        if not isinstance(code, str) or not code.strip() or "\0" in code or len(code.encode("utf-8")) > _MAX_CODE_BYTES:
            raise SandboxError("分析代码不能为空，最多 32 KiB。")
        if not isinstance(inputs, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in inputs.items()
        ):
            raise SandboxError("输入必须是别名与文本的映射。")
        if sum(len(k.encode()) + len(v.encode()) for k, v in inputs.items()) > self._input:
            raise SandboxError("沙箱输入超限，请先筛选数据。")
        return json.dumps(inputs, ensure_ascii=False).encode("utf-8")

    def _decode(self, stdout: bytes, stderr: bytes) -> SandboxResult:
        frames = [line[len(_MARKER):] for line in stderr.split(b"\n") if line.startswith(_MARKER)]
        if len(frames) > 1 or (frames and not frames[0].startswith(b'"')):
            raise SandboxError("每次只能提交一份文本或 JSON 产物。")
        try:
            text = stdout.decode("utf-8")
            output = json.loads(frames[0].decode("utf-8")) if frames else None
            total = len(stdout) + len((output or "").encode("utf-8"))
        except (UnicodeError, ValueError):
            raise SandboxError("沙箱只接受 UTF-8 文本或 JSON 输出。") from None
        if "\0" in text or (output and "\0" in output):
            raise SandboxError("沙箱不接受二进制输出。")
        if total > self._output:
            raise SandboxError("沙箱输出超限，请减少输出。")
        return SandboxResult(stdout=text, output=output)

    async def _acquire(self) -> None:
        # 同一事件循环内，检查与登记之间不让出执行权。取消和超时只归还已登记的排队位置。
        if not self._slots.locked():
            await self._slots.acquire()
            return
        if self._waiting >= self._queue_limit:
            raise SandboxError("沙箱等待队列已满，请稍后重试。")
        self._waiting += 1
        try:
            async with asyncio.timeout(self._queue_timeout):
                await self._slots.acquire()
        except TimeoutError:
            raise SandboxError("沙箱排队超时，请稍后重试。") from None
        finally:
            self._waiting -= 1

    @asynccontextmanager
    async def reserve(self) -> AsyncIterator[SandboxExecutor]:
        if not self.available():
            raise SandboxError("Python 沙箱不可用，请检查可选依赖。")
        await self._acquire()
        owner = asyncio.current_task()

        async def execute(code: str, inputs: dict[str, str]) -> SandboxResult:
            nonlocal owner
            # 防止把执行函数交给后台任务，在持有人离开上下文后继续占用资源。
            if owner is None or asyncio.current_task() is not owner:
                raise SandboxError("沙箱名额只能由申请任务在有效期内使用一次。")
            owner = None
            return await self._execute(code, inputs)

        try:
            yield execute
        finally:
            owner = None
            self._slots.release()

    async def run(self, code: str, inputs: dict[str, str]) -> SandboxResult:
        async with self.reserve() as execute:
            return await execute(code, inputs)

    async def _execute(self, code: str, inputs: dict[str, str]) -> SandboxResult:
        try:
            from wasi_python import run_async

            # 无状态 run_async 取消时会中断来宾并等工作线程退出，之后再释放并发名额。
            stdin = await asyncio.to_thread(self._encode, code, inputs)
            done = await run_async(
                ["-c", _PRELUDE + code], stdin=stdin,
                root=False, grants=(), mounts=(), env={}, tools=None, host=None, cache_dir=False,
                deadline_s=self._timeout, memory_bytes=self._memory, output_bytes=self._output,
            )
        except SandboxError:
            raise
        except Exception:
            raise SandboxError("无法启动或运行 Python 隔离环境。") from None
        if done.trapped == "deadline":
            raise SandboxError("沙箱执行超时。")
        if done.truncated:
            raise SandboxError("沙箱输出超限，请减少输出。")
        if done.trapped or done.exit_code != 0:
            # 只公开已知异常类型，避免把输入、traceback 或底层宿主错误发回模型。
            kind = done.stderr.rstrip().rpartition(b"\n")[2].partition(b":")[0]
            if kind in _PUBLIC_ERRORS:
                raise SandboxError(f"沙箱执行失败（{kind.decode('ascii')}），请检查代码和输入。")
            raise SandboxError("沙箱执行未成功，请检查代码、输入与内存限制。")
        return self._decode(done.stdout, done.stderr)
