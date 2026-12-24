"""部署环境的百炼凭证加载与解密。

对外只暴露 load_credential()，返回 AgentScope 的凭证对象；
密钥来源的优先级和合法性校验都收敛在这里。
"""

import os
import subprocess
from pathlib import Path

from agentscope.credential import DashScopeCredential

from app.settings import DASHSCOPE_SECRET


def load_credential() -> DashScopeCredential:
    """按优先级解析 API Key 并构建凭证：环境变量 > 本机加密文件。"""
    api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not api_key and (key_file := os.getenv("DASHSCOPE_API_KEY_FILE")):
        api_key = Path(key_file).read_text(encoding="utf-8-sig").strip()
    if not api_key and DASHSCOPE_SECRET.is_file():
        api_key = read_windows_secret(DASHSCOPE_SECRET)
    if not api_key:
        raise RuntimeError("请设置 DASHSCOPE_API_KEY，或配置本机加密的百炼密钥。")
    # sk-sp- 是 Token Plan 套餐专用密钥，官方只授权交互式编程工具使用，
    # 不允许自建后端直接调 API，所以这里直接拒绝而不是留到运行时 401。
    if api_key.startswith("sk-sp-"):
        raise RuntimeError("此 FastAPI 后端需要百炼按量付费 API Key，不能使用套餐专用的 sk-sp- 密钥。")
    return DashScopeCredential(api_key=api_key)


def read_windows_secret(path: Path) -> str:
    """读取用当前 Windows 帐号加密的 PowerShell SecureString 文件。

    加密基于 Windows DPAPI，密钥与帐号绑定：换帐号或换机器都无法解密，
    因此借 PowerShell 的 Import-Clixml 在子进程里解密，明文只经过管道不落盘。
    """
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "$secret = Import-Clixml -LiteralPath 'dashscope-key.xml'; "
        "[Console]::Write([System.Net.NetworkCredential]::new('', $secret).Password)"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=path.parent,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("读取本机加密的百炼密钥失败。请使用保存密钥的 Windows 帐号启动。") from None
    return result.stdout.strip()
