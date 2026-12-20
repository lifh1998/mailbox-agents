"""授权前置、召回质量、预算与遗忘期间的并发访问。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from core import Memory
from core.adapters.sqlite import SQLiteStorage
from core.domain.identity import MemberIdentity, conversation_key, member_key
from core.domain.jobs import JobStopped
from core.domain.memory import MemoryValidationError
from core.memory import MemoryService


class MemoryServiceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.db = self.enterContext(closing(SQLiteStorage(path)))
        self.db.bind_roles((MemberIdentity("research", "Analyst", "Analyst"),))
        self.service = MemoryService(self.db.memories, Memory())
        self.leader = self.begin("alice", "one")

    def begin(self, user, session):
        request = self.db.enqueue_message(conversation_key(user, session), "query", None)
        return self.service.bind(self.db.claim_job(request.job_id), "leader")

    def test_only_owner_can_manage_private_or_shared_entries(self):
        private = self.leader.remember("仅自己掌握的资料")
        shared = self.leader.remember("交流时请使用中文", scope="user")
        job = self.leader.job
        self.db.send_mail(job, member_key(job.conversation_id, "Analyst"), "Leader", "Review", "assign")
        other_job = self.db.claim_job(self.db.pending_jobs()[0].job_id)
        expert = self.service.bind(other_job, "research")
        self.assertEqual([m["memory_id"] for m in expert.list_memories()], [shared["memory_id"]])
        for receipt in private, shared:
            with self.assertRaises(MemoryValidationError):
                expert.preview_forget(receipt["memory_id"])
            with self.assertRaises(MemoryValidationError):
                expert.forget(receipt["memory_id"])
        with self.assertRaises(MemoryValidationError):
            self.service.bind(other_job, "leader")
        with self.assertRaises(MemoryValidationError):
            expert.remember("越权", scope="user")
        self.assertEqual(self.begin("bob", "one").list_memories(), [])

    def test_previews_normalization_ttl_and_content_validation(self):
        original = self.leader.remember("简短回答", key="ＦＯＲＭＡＴ")
        preview = self.leader.preview_remember("使用表格", key=" format ")
        self.assertIn(original["memory_id"], preview)
        self.assertIn("简短回答", preview)
        replacement = self.leader.remember("使用表格", key="format")
        self.assertEqual(replacement["version"], 2)
        self.assertIsNone(replacement["expires_at"])
        self.assertIn("14 天", self.leader.preview_remember("临时信息", category="temporary"))
        for text in ("密码是123456", "api_key = value", "Bearer my-secret", "私钥\x00", "x" * 501):
            with self.assertRaises(MemoryValidationError):
                self.leader.preview_remember(text)
        for args in ({"importance": float("nan")}, {"importance": True}, {"key": ""}, {"category": "grant"}):
            with self.assertRaises(MemoryValidationError):
                self.leader.remember("unsafe", **args)
        with self.assertRaises(MemoryValidationError):
            self.leader.list_memories(limit=21)

    async def test_rank_prefers_original_identifier_and_strictly_limits_background(self):
        self.leader.remember("WO-2401 缺少八块钢板", category="episode", importance=0.1)
        self.leader.remember("WO-2402 缺少五块钢板", category="episode", importance=1)
        self.leader.remember("默认用表格", category="preference")
        session = self.begin("alice", "two")
        hits = session.recall("WO-2401 钢板", category="episode")
        self.assertEqual([m["content"] for m in hits], ["WO-2401 缺少八块钢板"])
        self.assertEqual(session.recall("气候"), [])

        async def measure(text):
            return len(text)

        background = await session.background("WO-2401", measure)
        self.assertIn("默认用表格", background)
        self.assertIn("WO-2401", background)
        self.assertNotIn("WO-2402", background)
        tiny = MemoryService(self.db.memories, Memory(token_budget=20)).bind(session.job, "leader")
        self.assertIsNone(await tiny.background("WO-2401", measure))
        self.assertEqual(len(session.list_memories(offset=1, limit=1)), 1)

    async def test_forget_during_token_count_prevents_injection(self):
        item = self.leader.remember("仅在必要时显示图表")
        concurrent = self.begin("alice", "two")

        async def measure(_):
            concurrent.forget(item["memory_id"])
            return 1

        self.assertIsNone(await self.leader.background("图表", measure))
        self.assertFalse(self.leader.list_memories())

    async def test_sensitive_queries_do_not_reach_a_custom_encoder(self):
        self.leader.remember("表格")
        with patch.object(self.service.retriever, "rank") as rank:
            self.assertIsNone(await self.leader.background("api_key=confidential", AsyncMock()))
            with self.assertRaises(MemoryValidationError):
                self.leader.recall("api_key=confidential")
            rank.assert_not_called()

    async def test_failed_lookup_is_optional_but_cancel_propagates(self):
        for error in (RuntimeError("do not leak"), JobStopped()):
            with patch.object(self.db.memories, "candidates", side_effect=error):
                if isinstance(error, JobStopped):
                    with self.assertRaises(JobStopped):
                        await self.leader.background("question", AsyncMock())
                else:
                    with self.assertLogs("core.memory.service", level="WARNING") as logs:
                        self.assertIsNone(await self.leader.background("question", AsyncMock()))
                    self.assertNotIn("do not leak", str(logs.output))

    def test_encoder_only_receives_authorized_data(self):
        seen = []

        class Encoder:
            def encode(self, text):
                seen.append(text)
                return {"custom": 1.0}

        self.begin("bob", "one").remember("other-user")
        self.leader.remember("own-history", category="fact")
        memory = MemoryService(self.db.memories, Memory(), encoder=Encoder()).bind(self.leader.job, "leader")
        self.assertEqual(memory.recall("unrelated")[0]["content"], "own-history")
        self.assertNotIn("other-user", str(seen))
