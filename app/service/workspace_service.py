"""以当前用户在该会话的 Leader 视角展示文件，始终通过授权读取接口。"""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass

from core.features.workspace.documents import public_document
from core.features.workspace.models import PROTECTED_KINDS, Artifact, ArtifactError
from core.features.workspace.ports import ArtifactReader


@dataclass(frozen=True)
class WorkspaceService:
    reader: Callable[[str], ArtifactReader]

    @staticmethod
    def _file(item: Artifact) -> dict:
        return {
            "result_id": item.result_id, "name": item.name, "kind": item.kind, "scope": item.scope,
            "size_bytes": item.size_bytes, "created_at": item.created_at, "pinned": item.pinned,
            "expires_at": None if item.pinned or item.kind in PROTECTED_KINDS else item.expires_at,
        }

    def page(self, conversation: str, offset: int, limit: int) -> dict:
        reader = self.reader(conversation)
        items = reader.visible(limit + 1, offset)
        return {
            "usage": asdict(reader.usage()),
            "files": [self._file(item) for item in items[:limit]],
            "next_offset": offset + limit if len(items) > limit else None,
        }

    async def download(self, conversation: str, result_id: str) -> tuple[str, str]:
        reader = self.reader(conversation)
        item = await asyncio.to_thread(reader.get, result_id)
        raw = await reader.aread(result_id)
        try:
            document = await asyncio.to_thread(public_document, raw)
        except (RecursionError, ValueError, OverflowError):
            raise ArtifactError("无法生成可下载的文本。") from None
        # 返回与模型分页一致的视图，不直接向 HTTP 暴露后端原件。
        return item.name, document.text
