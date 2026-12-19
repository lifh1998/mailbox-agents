"""仅将模型代码交给独立、无宿主挂载的 WASI Python 实例。"""

import asyncio
import json
import math
from importlib import metadata, util

from core.ports.sandbox import Sandbox, SandboxError, SandboxResult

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
    ) -> None:
        if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("沙箱执行时限必须是有限正数。")
        if any(type(n) is not int or n <= 0 for n in (memory_bytes, output_bytes, max_concurrency, input_bytes)):
            raise ValueError("沙箱内存、输入、输出和并发上限必须为正整数。")
        self._timeout = timeout_seconds
        self._memory = memory_bytes
        self._input = input_bytes
        self._output = output_bytes
        self._slots = asyncio.Semaphore(max_concurrency)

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

    async def run(self, code: str, inputs: dict[str, str]) -> SandboxResult:
        if not self.available():
            raise SandboxError("Python 沙箱不可用，请检查可选依赖。")
        async with self._slots:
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
