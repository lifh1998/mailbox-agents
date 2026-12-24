"""跨模块协议中的工具标识。日志脱敏、审批和历史过滤应使用同一套名称。"""

ASK_USER_TOOL = "ask_user"
MEMORY_READ_TOOLS = frozenset({"recall", "list_memories", "search_history"})
MEMORY_WRITE_TOOLS = frozenset({"remember", "forget"})
MEMORY_TOOLS = MEMORY_READ_TOOLS | MEMORY_WRITE_TOOLS
