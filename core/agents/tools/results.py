"""只读快照工具。模型只能引用已授权的结果，无法指定文件系统位置。"""

import asyncio
import json
import re
from datetime import datetime, timezone

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolChunk

from core.agents.messages import public_text
from core.domain.artifacts import Artifact, ArtifactError
from core.domain.jobs import Job
from core.domain.result_query import ResultDocument
from core.ports.artifacts import ArtifactStore

RESULT_TOOLS = frozenset({"read_result", "query_result"})
RESULT_REF = "team.result_id"
_FIELD = r"(?:api[_-]?key|password|authorization|(?:access_|refresh_)?token|secret|cookie)"
_PRIVATE = re.compile(_FIELD, re.I)
_INLINE_SECRET = re.compile(rf"(?<!\w){_FIELD}[\"']?\s*[:=]", re.I)


def _redact(value):
    if isinstance(value, dict):
        return {k: "***" if _PRIVATE.fullmatch(k) else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        # 嵌套为字符串的凭据或畸形 JSON 不能安全定位值边界，保守掩码整段。
        return "***" if _INLINE_SECRET.search(value) else public_text(value)
    return value


def public_document(text: str) -> ResultDocument:
    """先掩码再分页，以免从字段中段读取时绕开日志和预览的凭据掩码。"""
    return ResultDocument.parse(text, transform=_redact)


def describe(item: Artifact) -> dict:
    return {
        "result_id": item.result_id,
        "tool": item.tool_name,
        "created_at": datetime.fromtimestamp(item.created_at, timezone.utc).isoformat(timespec="seconds"),
        "size_bytes": item.size_bytes,
    }


def _execute(text: str, query: bool, parameters: dict) -> dict:
    document = public_document(text)
    return (document.query if query else document.read)(**parameters)


def _error(message: str) -> ToolChunk:
    return ToolChunk(
        state=ToolResultState.ERROR,
        content=[TextBlock(text=json.dumps({"error": message}, ensure_ascii=False))],
    )


def result_tools(store: ArtifactStore, job: Job) -> list[FunctionTool]:
    """将当前执行身份绑定在程序里。通用工具不接受 actor 或 session 参数。"""
    async def run(result_id: str, *, query: bool, **kwargs) -> str | ToolChunk:
        try:
            store.charge(job, store.read_limit)
            raw = await store.aread(job, result_id)
            result = await asyncio.to_thread(_execute, raw, query, kwargs)
            return json.dumps({"result_id": result_id, **result}, ensure_ascii=False, allow_nan=False)
        except ArtifactError as exc:
            return _error(str(exc))
        except (RecursionError, ValueError, OverflowError):
            return _error("结果格式过于复杂或数值超出范围。")

    async def read_result(
        result_id: str, offset: int = 0, limit: int = 20, fields: list[str] | None = None,
        search: str | None = None, path: str | None = None,
    ) -> str | ToolChunk:
        """读取快照。按行或记录分页，search 搜索文本，fields 选择列，path 点路径选择节点或 $ 按字符读。按 next_offset 继续。"""
        return await run(result_id, query=False, offset=offset, limit=limit, fields=fields, search=search, path=path)

    async def query_result(
        result_id: str, filters: list[dict] | None = None, order_by: str | None = None,
        descending: bool = False, group_by: list[str] | None = None, metrics: list[dict] | None = None,
        offset: int = 0, limit: int = 20, fields: list[str] | None = None, path: str | None = None,
    ) -> str | ToolChunk:
        """全量筛选、排序与聚合后分页。filters 使用 field、operator（eq/ne/lt/lte/gt/gte/contains）、value。
        metrics 使用 function（count/sum/avg/min/max）和 field，count 无需字段。按 next_offset 翻页。
        """
        return await run(
            result_id, query=True, filters=filters, order_by=order_by, descending=descending,
            group_by=group_by, metrics=metrics, offset=offset, limit=limit, fields=fields, path=path,
        )

    allow = PermissionDecision(behavior=PermissionBehavior.ALLOW, message="只读访问当前角色的结果快照")
    return [FunctionTool(fn, is_read_only=True, is_concurrency_safe=False, permission=allow)
            for fn in (read_result, query_result)]
