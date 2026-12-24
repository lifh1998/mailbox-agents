"""索引投递与 Milvus 的边界验收。固定向量验证检索协议，不调用付费服务。"""

import asyncio
import json
from contextlib import AsyncExitStack, closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

import httpx
from openai import AsyncOpenAI

from app.bootstrap.resources import _semantic_memory
from app.settings import MilvusSettings, RuntimeSettings
from core import Memory, TeamApp, create_team_service
from core.contracts.identity import conversation_key
from core.features.memory.models import VectorHit
from core.features.memory.semantic import SemanticMemory
from core.features.memory.service import MemoryService
from core.features.memory.workers.indexing import MemoryIndexWorker
from tests.support.model import ScriptedModel, text_response
from tests.support.postgres import TestStorage


class MemoryIndexTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(closing(TestStorage(self.path / "index")))
        self.store = self.db.memories
        self.queue = self.store.index_queue
        self.config = Memory(auto_extract=False)

    def begin(self, session, semantic=None):
        job = self.db.enqueue_message(conversation_key("alice", session), "query", None)
        service = MemoryService(self.store, self.config, semantic=semantic)
        return service.bind(self.db.claim_job(job.job_id), "leader")

    async def test_backfill_retries_and_late_revision_cannot_replace_or_revive_content(self):
        owner = self.begin("one")
        first = owner.remember("轿车停在地库", key="parking", category="fact")
        index = AsyncMock()
        semantic = SemanticMemory("one", AsyncMock(), index)
        worker = MemoryIndexWorker(self.queue, semantic)
        late = self.queue.claim()
        current = owner.remember("轿车停在路边", key="parking", category="fact")
        # 新版无需等待旧版上传。失效的旧租约保持到在途 RPC 完成或超时。
        index.upsert.side_effect = TimeoutError
        with self.assertLogs("core.features.memory.workers.indexing", "WARNING"):
            self.assertTrue(await worker.run_once())
        self.assertIsNone(self.queue.claim())
        self.assertFalse(self.queue.complete(late))
        self.assertTrue(await worker.run_once())
        index.delete.assert_awaited_once_with(first["memory_id"], 1)
        index.upsert.side_effect = None
        with patch("core.adapters.postgres.memory.index_queue.time", return_value=late.entry.created_at + 301):
            self.assertTrue(await worker.run_once())
        self.assertEqual(index.upsert.await_args.args[0].version, current["version"])
        self.queue.configure("one")
        self.assertIsNone(self.queue.claim())
        self.queue.configure("one", rebuild=True)
        self.assertTrue(await worker.run_once())
        owner.forget(first["memory_id"])
        self.assertTrue(await worker.run_once())
        index.delete.assert_awaited_with(first["memory_id"], 2)
        self.assertIsNone(self.queue.claim())

    async def test_cancellation_releases_lease_and_expiry_schedules_deletion(self):
        semantic = SemanticMemory("one", AsyncMock(), AsyncMock())
        worker = MemoryIndexWorker(self.queue, semantic)
        item = self.begin("one").remember("临时地点", category="temporary")
        semantic.encoder.encode.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await worker.run_once()
        ticket = self.queue.claim()
        self.assertEqual(ticket.attempts, 1)
        self.assertTrue(self.queue.complete(ticket))
        self.assertIsNone(self.queue.claim())
        with patch("core.adapters.postgres.memory.index_queue.time", return_value=ticket.entry.expires_at):
            self.assertTrue(await worker.run_once())
        semantic.index.delete.assert_awaited_once_with(item["memory_id"], 1)

    async def test_unreachable_index_skips_encoding_and_slow_encoder_falls_back(self):
        index, encoder = AsyncMock(), AsyncMock()
        semantic = SemanticMemory("one", encoder, index, timeout=0.1)
        owner = self.begin("first", semantic)
        owner.remember("紧急出口在东侧", category="fact")
        expected = owner.recall("紧急出口")
        index.prepare.side_effect = ConnectionError
        self.assertEqual(await owner.arecall("紧急出口"), expected)
        encoder.encode.assert_not_awaited()
        index.prepare.side_effect = None

        async def stalled(_):
            await asyncio.Event().wait()

        encoder.encode.side_effect = stalled
        async with asyncio.timeout(2):
            self.assertEqual(await owner.arecall("紧急出口"), expected)
        index.search.assert_not_awaited()
        encoder.encode.side_effect = None
        index.search.return_value = [VectorHit(expected[0]["memory_id"], 1, 0.1)]
        self.assertEqual(await owner.arecall(" unrelated "), [])

    async def test_manual_memory_syncs_with_extraction_disabled(self):
        owner = self.begin("first")
        owner.remember("记忆投递", category="fact")
        self.db.finish_job(owner.job, "succeeded")
        index = AsyncMock()
        encoder = AsyncMock()
        encoder.encode.return_value = [1.0]
        semantic = SemanticMemory("team", encoder, index)
        model = ScriptedModel(lambda *_: text_response("ok"))
        async with TeamApp(memory=self.config).open(self.db, model, semantic=semantic):
            async with asyncio.timeout(5):
                while not index.upsert.await_count:
                    await asyncio.sleep(0.02)
            index.upsert.assert_awaited_once()
            encoder.encode.assert_awaited_once_with("记忆投递")
        self.assertIsNone(self.queue.claim())

    @skipUnless(find_spec("milvus_lite"), "安装 requirements-milvus.txt 后运行真实 Milvus Lite 验收")
    async def test_milvus_persistence_filters_versions_and_semantic_recall(self):
        settings = RuntimeSettings(
            namespace="test", memory=self.config,
            milvus=MilvusSettings(uri=str(self.path / "vectors.db"), timeout=15),
        )

        def embed(request):
            self.assertEqual(request.url.path, "/v1/embeddings")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "qwen3.7-text-embedding-flash")
            self.assertEqual(body["dimensions"], 512)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0] + [0.0] * 511}]})

        http = httpx.AsyncClient(transport=httpx.MockTransport(embed))
        self.addAsyncCleanup(http.aclose)
        client = AsyncOpenAI(api_key="offline", base_url="https://test.invalid/v1", http_client=http)
        model = SimpleNamespace(client=client)
        # 历史与记忆共用集合和投递器，两者都不能进入另一方的候选列表。
        team = create_team_service(
            self.db, ScriptedModel(lambda *_: text_response("建议先检查水泵。")),
            memory=Memory(auto_extract=False, history=True),
        )
        self.addAsyncCleanup(team.shutdown)
        job = await team.submit(conversation_key("alice", "earlier"), "检修设备")
        await team.runtime.run(self.db.claim_job(job.job_id))
        owner = self.begin("first")
        shared = owner.remember("轿车停在地库", key="parking", scope="user", category="fact")
        owner.remember("私人记录", category="episode")
        async with AsyncExitStack() as stack:
            semantic = _semantic_memory(settings, model, stack)
            worker = MemoryIndexWorker(self.queue, semantic)
            for _ in range(3):
                self.assertTrue(await worker.run_once())
            self.assertIsNone(self.queue.claim())

        async with AsyncExitStack() as stack:
            semantic = _semantic_memory(settings, model, stack)
            worker = MemoryIndexWorker(self.queue, semantic)
            other = self.begin("second", semantic)
            self.assertEqual(other.recall("汽车放哪儿"), [])
            result, = await other.arecall("汽车放哪儿", category="fact")
            self.assertEqual(result["content"], "轿车停在地库")
            search = semantic.search
            historical, = await search("alice", "leader", "q", category="history", limit=5)
            self.assertTrue(historical.memory_id.startswith("hist_"))
            self.assertEqual(await search("alice", "expert", "q", category="history", limit=5), [])
            self.assertEqual(len(await search("alice", "leader", "q", category=None, limit=5)), 2)
            self.assertEqual(await search("bob", "leader", "q", category=None, limit=5), [])
            hits = await search("alice", "expert", "q", category=None, limit=5)
            self.assertEqual([row.memory_id for row in hits], [shared["memory_id"]])
            self.assertEqual(await search("alice", "expert", "q", category="episode", limit=5), [])
            owner.remember("轿车停在路边", key="parking", scope="user", category="fact")
            self.assertEqual(await other.arecall("汽车放哪儿", category="fact"), [])
            for _ in range(2):
                self.assertTrue(await worker.run_once())
            revised, = await search("alice", "expert", "q", category="fact", limit=5)
            self.assertEqual(revised.version, 2)
            owner.forget(shared["memory_id"])
            self.assertEqual(await other.arecall("汽车放哪儿", category="fact"), [])
            self.assertTrue(await worker.run_once())
            self.assertEqual(await search("alice", "leader", "q", category="fact", limit=5), [])
