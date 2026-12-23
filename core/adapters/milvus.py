"""受限的 Milvus 记忆索引。正文、来源和权限判定始终留在主存储。"""

import asyncio
import json
import logging
import math
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from threading import get_ident
from time import time_ns
from typing import TYPE_CHECKING, TypeVar

from core.domain.memory import MEMORY_CATEGORIES, MemoryEntry
from core.domain.memory_history import HistoryPassage
from core.domain.memory_index import VectorHit

if TYPE_CHECKING:
    from pymilvus import MilvusClient

_T = TypeVar("_T")
_RPC_TIMEOUT = 4
_NEVER_EXPIRES = 2**63 - 1


def _scope(user_id: str, role_id: str) -> str:
    """联合摘要区分共享与私有空间，也避免将用户输入拼进过滤表达式。"""
    return sha256(json.dumps([user_id, role_id], separators=(",", ":")).encode()).hexdigest()


class MilvusMemoryIndex:
    """单个实例串行复用 SDK 连接。受调用方取消的 RPC 仍占用执行槽，直到线程退出。"""

    def __init__(self, uri: str, collection: str, dimension: int, *, token: str = ""):
        self._uri = uri
        self._name = collection
        self._dimension = dimension
        self._token = token
        self._client: MilvusClient | None = None
        self._stop_lite: Callable[[], None] | None = None
        self._slot = asyncio.Lock()
        self._closed = False

    def _connect(self) -> "MilvusClient":
        from pymilvus import DataType, MilvusClient

        if self._uri.endswith(".db") and "://" not in self._uri:
            from milvus_lite.server_manager import server_manager_instance

            self._stop_lite = partial(server_manager_instance.release_server, self._uri)
        client = MilvusClient(uri=self._uri, token=self._token, timeout=_RPC_TIMEOUT)
        try:
            if not client.has_collection(self._name, timeout=_RPC_TIMEOUT):
                schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
                schema.add_field("revision", DataType.VARCHAR, is_primary=True, max_length=256)
                schema.add_field("scope_hash", DataType.VARCHAR, max_length=64)
                schema.add_field("category", DataType.VARCHAR, max_length=32)
                schema.add_field("expires_ms", DataType.INT64)
                schema.add_field("embedding", DataType.FLOAT_VECTOR, dim=self._dimension)
                client.create_collection(self._name, schema=schema, timeout=_RPC_TIMEOUT)
            # 建表中途退出时，下次连接仍能补齐索引并加载。
            if not client.list_indexes(self._name, timeout=_RPC_TIMEOUT):
                params = client.prepare_index_params()
                params.add_index(field_name="embedding", index_type="FLAT", metric_type="COSINE")
                client.create_index(self._name, params, timeout=_RPC_TIMEOUT)
            client.load_collection(self._name, timeout=_RPC_TIMEOUT)
            return client
        except Exception:
            client.close()
            raise

    def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.close()

    def _release(self) -> None:
        try:
            self._disconnect()
        finally:
            # SDK 关闭连接后 Lite 服务仍持有文件。仅释放本实例专用的本地路径。
            if self._stop_lite:
                self._stop_lite()
                self._stop_lite = None

    def _invoke(self, operation: Callable[["MilvusClient"], _T]) -> _T:
        # PyMilvus 默认会记录 RPC 异常原文。只抑制本次工作线程的 SDK 错误日志。
        thread_id = get_ident()
        logger = logging.getLogger("pymilvus.decorators")

        def other_thread(record: logging.LogRecord) -> bool:
            return record.thread != thread_id

        logger.addFilter(other_thread)
        try:
            if self._client is None:
                self._client = self._connect()
            return operation(self._client)
        except Exception:
            self._disconnect()
            raise RuntimeError("Milvus 索引操作失败。") from None
        finally:
            logger.removeFilter(other_thread)

    def _finish(self, future: asyncio.Future) -> None:
        self._slot.release()
        if not future.cancelled():
            future.exception()  # 调用方可能已超时，回收迟到的异常。

    async def _run(self, operation: Callable[["MilvusClient"], _T]) -> _T:
        async with asyncio.timeout(15):
            await self._slot.acquire()
            try:
                if self._closed:
                    raise RuntimeError("Milvus 索引已关闭。")
                future = asyncio.get_running_loop().run_in_executor(None, self._invoke, operation)
            except Exception:
                self._slot.release()
                raise
            future.add_done_callback(self._finish)
            return await asyncio.shield(future)

    async def prepare(self) -> None:
        if self._client is None or self._closed:
            await self._run(lambda _: None)

    async def aclose(self) -> None:
        self._closed = True
        async with self._slot:
            await asyncio.to_thread(self._release)

    async def upsert(self, entry: MemoryEntry | HistoryPassage, vector: list[float]) -> None:
        row = {
            "revision": f"{entry.memory_id}:{entry.version}",
            "scope_hash": _scope(entry.user_id, entry.role_id),
            "category": entry.category,
            "expires_ms": math.ceil(entry.expires_at * 1000) if entry.expires_at is not None else _NEVER_EXPIRES,
            "embedding": vector,
        }
        await self._run(lambda client: client.upsert(self._name, data=[row], timeout=_RPC_TIMEOUT))

    async def delete(self, memory_id: str, version: int) -> None:
        ids = [f"{memory_id}:{version}"]
        await self._run(lambda client: client.delete(self._name, ids=ids, timeout=_RPC_TIMEOUT))

    async def search(
        self, user_id: str, role_id: str, vector: list[float], *, category: str | None, limit: int,
    ) -> list[VectorHit]:
        scopes = [_scope(user_id, ""), _scope(user_id, role_id)]
        where = f"scope_hash in {json.dumps(scopes)} and expires_ms > {time_ns() // 1_000_000}"
        # 历史与记忆在同一集合投递，先分开候选池，避免旧对话挤占记忆的 Top K。
        if category == HistoryPassage.category:
            if role_id != HistoryPassage.role_id:
                return []
            where += ' and category == "history"'
        elif category is None:
            where += ' and category != "history"'
        else:
            if category not in MEMORY_CATEGORIES:
                raise ValueError("未知记忆类别。")
            where += f' and category == "{category}"'
        results = await self._run(lambda client: client.search(
            self._name, data=[vector], anns_field="embedding", filter=where, limit=limit,
            output_fields=["revision"],
            search_params={"metric_type": "COSINE"}, consistency_level="Strong", timeout=_RPC_TIMEOUT,
        ))
        if not results:
            return []
        hits = []
        for row in results[0]:
            # SDK 返回自定义主键名，部分版本使用统一的 id。
            revision = row.get("revision", row.get("id"))
            if not isinstance(revision, str):
                continue
            memory_id, _, version = revision.rpartition(":")
            if not memory_id or not version.isdecimal():
                continue
            score = float(row["distance"])
            if math.isfinite(score) and -1.00001 <= score <= 1.00001:
                hits.append(VectorHit(memory_id, int(version), min(score, 1.0)))
        return hits
