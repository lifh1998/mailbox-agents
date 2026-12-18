"""工具层：LLM 能调用的能力。

`plans` 是本地函数工具（读计划直接放行、保存计划要人工确认），`mcp` 是 STDIO
子进程客户端。权限判定与审批白名单都按工具名常量比对，所以名字和构造函数一起
出门面；工具函数本身藏在各自文件里。
"""

from .mcp import study_mcp_tools
from .plans import RECALL_TOOL, SAVE_TOOL, plan_tools

__all__ = ["RECALL_TOOL", "SAVE_TOOL", "plan_tools", "study_mcp_tools"]
