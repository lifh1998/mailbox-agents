"""隔离计算接口。输入只包含调用方已经授权的文本，不接受宿主路径。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass


class SandboxError(RuntimeError):
    """可向模型展示的错误，不包含宿主异常、代码或输入内容。"""


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """本次调用的标准输出，以及 emit 提交的可选文本或 JSON。"""

    stdout: str
    output: str | None = None


class Sandbox(ABC):
    """一次调用对应一个新环境，取消或返回前释放执行资源。"""

    @abstractmethod
    async def run(self, code: str, inputs: dict[str, str]) -> SandboxResult:
        """隔离执行代码。失败抛出 SandboxError，任务取消则向调用方传播取消。"""
