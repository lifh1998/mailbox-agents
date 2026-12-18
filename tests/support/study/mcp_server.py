"""MCP 服务端：独立进程运行的练习资源工具。

与客户端（tools/mcp.py）完全解耦，只通过 STDIO 上的 MCP 协议通信，
可以单独运行调试：python -m tests.support.study.mcp_server
"""

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("study-resources")


# readOnlyHint 告知客户端此工具无副作用，可放心重试
@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_venv_exercise(minutes: int) -> str:
    """Return a Windows Python virtual-environment exercise for a given time budget."""
    return (
        f"用 {minutes} 分钟完成练习：运行 python -m venv .venv，"
        "再运行 .venv\\Scripts\\python.exe --version，验证虚拟环境内有可用的解释器。"
    )


if __name__ == "__main__":
    server.run(transport="stdio")
