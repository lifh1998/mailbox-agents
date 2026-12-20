"""隔离计算接口。输入只包含调用方已经授权的文本，不接受宿主路径。"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass


class SandboxError(RuntimeError):
    """可向模型展示的错误，不包含宿主异常、代码或输入内容。"""


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """本次调用的标准输出，以及 emit 提交的可选文本或 JSON。"""

    stdout: str
    output: str | None = None


SandboxExecutor = Callable[[str, dict[str, str]], Awaitable[SandboxResult]]


class Sandbox(ABC):
    """一次调用对应一个新环境，取消或返回前释放执行资源。"""

    @asynccontextmanager
    async def reserve(self) -> AsyncIterator[SandboxExecutor]:
        """先取得名额，再准备输入。仅申请任务可在当前上下文使用执行函数一次。

        无并发限制的后端可以直接使用 run。有限制的后端应让直调与工具共用同一套准入规则。
        """
        yield self.run

    @abstractmethod
    async def run(self, code: str, inputs: dict[str, str]) -> SandboxResult:
        """隔离执行代码。失败抛出 SandboxError，任务取消则向调用方传播取消。"""
