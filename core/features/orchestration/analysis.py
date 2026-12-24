"""按本轮的工具能力构造 Plan 决策契约；所有分析仍走 SDK 调用、审批与审计链。"""

from functools import lru_cache
from typing import ClassVar, Literal, Union
from uuid import uuid4

from agentscope.message import ToolCallBlock
from agentscope.model import ChatResponse
from pydantic import BaseModel, ConfigDict, Field, create_model

from core.contracts.tools import MEMORY_READ_TOOLS
from core.features.memory.tools import Category
from core.features.workspace.models import MAX_ATTACHMENTS, AttachmentId
from core.features.workspace.results import RESULT_TOOLS
from core.features.workspace.service import EXECUTE_PYTHON, LIST_FILES, MAX_CODE_CHARS
from core.sdk.model_calls import ActionDecision

from .models import PlanError

ANALYSIS_TOOLS = RESULT_TOOLS | MEMORY_READ_TOOLS | {LIST_FILES, EXECUTE_PYTHON}


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    allowed: ClassVar[frozenset[str]]

    def validate_action(self, action: str) -> None:
        """对共用参数模型的工具做进一步约束。"""

    def call(self, action: str, available: set[str]) -> ChatResponse:
        if action not in self.allowed or action not in available:
            raise PlanError("当前工具不可用或参数不匹配。")
        self.validate_action(action)
        call = ToolCallBlock(id=uuid4().hex, name=action, input=self.model_dump_json(exclude_none=True))
        return ChatResponse(content=[call], is_last=True)


class _Page(_Arguments):
    allowed = frozenset({LIST_FILES, "list_memories"})
    offset: int = Field(default=0, ge=0)
    limit: int | None = Field(default=None, ge=1, le=20)

    def validate_action(self, action: str) -> None:
        if action == LIST_FILES and self.limit is not None and self.limit > 12:
            raise PlanError("文件目录每页最多 12 项。")


class _ListFiles(_Page):
    """只开放文件目录时保留原有工具的精确参数上限。"""

    allowed = frozenset({LIST_FILES})
    limit: int = Field(default=12, ge=1, le=12)


class _Recall(_Arguments):
    allowed = frozenset({"recall", "search_history"})
    query: str = Field(min_length=1, max_length=500)
    category: Category | None = None
    limit: int | None = Field(default=None, ge=1, le=20)

    def validate_action(self, action: str) -> None:
        if action == "search_history" and (self.category is not None or (self.limit or 0) > 5):
            raise PlanError("检索历史问答只接受 query 和不超过 5 的 limit。")


class _Compute(_Arguments):
    allowed = frozenset({EXECUTE_PYTHON})
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    files: dict[str, AttachmentId] | None = Field(default=None, max_length=MAX_ATTACHMENTS)
    output_name: str | None = None
    scope: Literal["task", "agent"] = "agent"


class _ResultArguments(_Arguments):
    """结构化模型只能提出快照操作。实际访问权、预算和表达式仍由只读工具校验。"""

    result_id: AttachmentId
    offset: int = 0
    limit: int = 20
    fields: list[str] | None = None
    path: str | None = None
    search: str | None = None
    filters: list[dict] | None = None
    order_by: str | None = None
    descending: bool | None = None
    group_by: list[str] | None = None
    metrics: list[dict] | None = None

    allowed = RESULT_TOOLS

    def validate_action(self, action: str) -> None:
        keys = set(self.model_dump(exclude_none=True))
        if action == "read_result" and keys - {"result_id", "offset", "limit", "fields", "path", "search"}:
            raise PlanError("读取快照不接受统计或排序参数。")
        if action == "query_result" and self.search is not None:
            raise PlanError("查询快照请使用 filters，文本搜索请用 read_result。")


@lru_cache(maxsize=48)
def analysis_schema(base: type[ActionDecision], available: frozenset[str]) -> type[ActionDecision]:
    """只扩展已装配的分析动作和参数，审批、发布等写操作不会进入该白名单。"""
    names = sorted(available & ANALYSIS_TOOLS)
    if not names:
        return base
    payloads = {**base.payloads, **dict.fromkeys(names, "arguments")}
    page = _Page if "list_memories" in names else _ListFiles
    models = tuple(cls for cls in (_ResultArguments, page, _Compute, _Recall) if cls.allowed.intersection(names))
    schema = create_model(
        "Analysis" + base.__name__, __base__=base,
        action=(Literal[tuple(payloads)], ...),
        arguments=(Union[models] | None, None),
    )
    schema.payloads = payloads
    return schema
