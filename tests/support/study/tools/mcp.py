"""MCP 客户端：通过 STDIO 连接本地 MCP 服务端子进程。"""

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from agentscope.mcp import MCPClient, StdioMCPConfig
from agentscope.tool import ToolBase


@asynccontextmanager
async def study_mcp_tools() -> AsyncIterator[dict[str, ToolBase]]:
    """发现学习资源服务的工具，生命周期内共享连接。

    用 sys.executable 保证子进程和主进程用同一个虚拟环境的解释器。
    """
    client = MCPClient(
        name="study",
        # stateful：整个服务期间复用同一条连接，而不是每次调用临时建连
        is_stateful=True,
        mcp_config=StdioMCPConfig(
            command=sys.executable,
            args=["-B", "-m", "tests.support.study.mcp_server"],
        ),
    )
    await client.connect()
    try:
        yield {tool.name: tool for tool in await client.list_tools()}
    finally:
        await client.close()
