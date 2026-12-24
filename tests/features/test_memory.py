"""跨会话记忆的关键回归。使用隔离的 PostgreSQL 和脚本模型。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from core import Memory, TeamApp, create_team_service
from core.contracts.identity import MemberIdentity, conversation_key, member_key
from core.features.memory.models import MemoryValidationError, VectorHit
from core.features.memory.service import MemoryService
from core.features.memory.tools import MemoryTools
from tests.support.model import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class ExtractionModel(ScriptedModel):
    """让后台提取停在模型调用中，便于验证前台不受阻、重启后可以继续。"""

    def __init__(self):
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.seen = []
        super().__init__(self.reply)

    def reply(self, messages, tools):
        self.seen.append([m.get_text_content() for m in messages])
        return text_response("Done")

    async def __call__(self, messages, *, tools, **kwargs):
        if len(tools) == 1 and tools[0]["function"]["name"] == "GenerateStructuredOutput":
            if set(tools[0]["function"]["parameters"]["properties"]) == {"items"}:
                self.entered.set()
                await self.resume.wait()
                return call_tools(tool_call("GenerateStructuredOutput", items=[
                    {"source": 0, "key": "format", "category": "preference", "content": "以后请按表格展示"},
                    {"source": 0, "key": "made-up", "category": "fact", "content": "用户没有说过的话"},
                ]))
        return await super().__call__(messages, tools=tools, **kwargs)


class MemoryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "memory"
        self.db = self.enterContext(closing(TestStorage(self.path)))
        self.service = MemoryService(self.db.memories, Memory())

    def begin(self, session, user="alice"):
        task = self.db.enqueue_message(conversation_key(user, session), "query", None)
        return self.service.bind(self.db.claim_job(task.job_id), "leader")

    async def test_manual_write_requires_approval_and_hides_body_from_tool_logs(self):
        content = "Prefer compact headings"
        room = conversation_key("alice", "one")
        call = call_tools(tool_call("remember", content=content, key="layout", scope="user"))
        responses = iter([call, text_response("Done")])
        model = ScriptedModel(lambda *_: next(responses))
        policy = Memory(auto_extract=False)
        sessions = create_team_service(self.db, model, memory=policy)
        try:
            request = await sessions.submit(room, "Save my preference")
            await sessions.runtime.run(self.db.claim_job(request.job_id))
            card = sessions.get(room).pending
            self.assertIn(content, card.plans[0])
            self.assertFalse(self.db.memories.candidates("alice", "leader"))
        finally:
            await sessions.shutdown()

        with closing(TestStorage(self.path)) as reopened:
            sessions = create_team_service(reopened, model, memory=policy)
            try:
                self.assertEqual(sessions.get(room).pending, card)
                answer = await sessions.interactions.approve(room, card.reply_id, tool_call_id=card.tool_call_id)
                await sessions.runtime.run(reopened.claim_job(answer.job_id))
                self.assertEqual(reopened.get_job(request.root_job_id).status, "succeeded")
                item, = reopened.memories.candidates("alice", "leader")
                self.assertEqual((item.content, item.role_id, item.explicit), (content, "", True))
                receipt, = reopened.interactions.for_job(request.job_id)
                self.assertTrue(receipt.effect_committed)
                self.assertEqual(json.loads(receipt.effect_output)["memory_id"], item.memory_id)
                self.assertNotIn(content, receipt.effect_output)
                self.assertNotIn(content, str(sessions.tasks.history(room, request.root_job_id)))
            finally:
                await sessions.shutdown()

    async def test_background_extraction_restarts_and_injects_only_verified_user_quotes(self):
        model = ExtractionModel()
        app = TeamApp(memory=Memory(enable_tools=False))
        self.enterContext(patch("core.features.memory.workers.base.POLL_SECONDS", .02))

        async def ask(team, session, text, user="alice"):
            room = conversation_key(user, session)
            task = await team.sessions.submit(room, text)
            async with asyncio.timeout(10):
                while team.sessions.get(room).busy:
                    await asyncio.sleep(.01)
            self.assertEqual(team.tasks.get(room, task.root_job_id).status, "succeeded")
            return str(model.seen[-1])

        preference = "以后请按表格展示"
        async with app.open(self.db, model) as team:
            await ask(team, "one", preference)
            await asyncio.wait_for(model.entered.wait(), 5)
            await ask(team, "one", "还有一件事")
            self.assertEqual(self.db.memories.candidates("alice", "leader"), [])

        model.resume.set()
        with closing(TestStorage(self.path)) as reopened:
            async with app.open(reopened, model) as team, asyncio.timeout(10):
                while not reopened.memories.candidates("alice", "leader"):
                    await asyncio.sleep(.01)
                item, = reopened.memories.candidates("alice", "leader")
                self.assertEqual(item.content, preference)
                self.assertFalse(item.explicit)
                self.assertIn(preference, await ask(team, "two", "查一下工单"))
                self.assertNotIn(preference, reopened.load(conversation_key("alice", "two")).model_dump_json())
                self.assertNotIn(preference, await ask(team, "two", "查一下工单", user="bob"))

    def test_visibility_and_management_are_bound_to_user_and_role(self):
        self.db.bind_roles((MemberIdentity("research", "Analyst", "Analyst"),))
        leader = self.begin("one")
        private = leader.remember("仅自己掌握的资料")
        shared = leader.remember("交流时请使用中文", scope="user")
        self.db.send_mail(leader.job, member_key(leader.job.conversation_id, "Analyst"), "Leader", "Read", "assign")
        work, = self.db.pending_jobs()
        job = self.db.claim_job(work.job_id)
        expert = self.service.bind(job, "research")
        self.assertEqual([m["memory_id"] for m in expert.list_memories()], [shared["memory_id"]])
        for item in private, shared:
            with self.assertRaises(MemoryValidationError):
                expert.forget(item["memory_id"])
        with self.assertRaises(MemoryValidationError):
            self.service.bind(job, "leader")
        with self.assertRaises(MemoryValidationError):
            expert.remember("越权", scope="user")
        expert.remember("专家专用")
        self.assertEqual(len(self.begin("two").list_memories()), 2)
        self.assertEqual(self.begin("one", user="bob").list_memories(), [])

    def test_normalized_updates_preserve_identity_and_filter_expired_entries(self):
        leader = self.begin("one")
        first = leader.remember("Use  Notes", key="ＬＡＹＯＵＴ")
        same = leader.remember("USE Notes", key="layout")
        self.assertEqual(first, same)
        self.assertEqual(leader.remember("use notes", key="other"), first)
        changed = leader.remember("换行展示", key="layout")
        self.assertEqual(changed["memory_id"], first["memory_id"])
        self.assertEqual(changed["version"], 2)
        temporary = leader.remember("明天出差", key="travel", category="temporary")
        stored = self.db.memories.find(leader.job.user_id, leader.role_id, temporary["memory_id"])
        self.assertIsNotNone(stored.expires_at)
        with patch("core.adapters.postgres.memory.store.time", return_value=stored.expires_at):
            remaining, = leader.list_memories()
            self.assertEqual(remaining["memory_id"], first["memory_id"])

    def test_forget_blocks_delayed_extraction_and_automatic_reinsertion(self):
        store = self.db.memories
        store.configure_extraction(True)
        self.db.finish_job(self.begin("old").job, "succeeded")
        ticket = store.claim()
        leader = self.begin("manual")
        note = leader.remember("Use Notes", key="layout", scope="user")
        leader.forget(note["memory_id"])

        def draft(key, content):
            return self.service.draft(role_id="", key=key, content=content, category="preference")

        self.assertTrue(store.complete(ticket, [draft("rewritten", "旧信息被改写")]))
        self.db.finish_job(self.begin("new").job, "succeeded")
        self.assertTrue(store.complete(store.claim(), [
            draft("layout", "不同内容"), draft("other", "ＵＳＥ notes"), draft("valid", "其他约定"),
        ]))
        self.assertEqual([item["key"] for item in leader.list_memories()], ["valid"])
        restored = leader.remember("Use Notes", key="layout", scope="user")
        self.assertNotEqual(restored["memory_id"], note["memory_id"])

    async def test_recall_matches_exact_identifiers_and_enforces_budget_and_sensitive_filter(self):
        leader = self.begin("one")
        leader.remember("WO-2401 缺少八块钢板", category="episode", importance=0.1)
        leader.remember("WO-2402 缺少五块钢板", category="episode", importance=1)
        leader.remember("默认用表格")
        session = self.begin("two")
        hits = session.recall("WO-2401 钢板", category="episode")
        self.assertEqual([m["content"] for m in hits], ["WO-2401 缺少八块钢板"])
        measure = AsyncMock(side_effect=len)
        background = await session.background("WO-2401", measure)
        self.assertIn("默认用表格", background)
        self.assertIn("WO-2401", background)
        self.assertNotIn("WO-2402", background)
        session.remember("WO-2402 默认用英文", category="preference")
        self.assertNotIn("WO-2402", await session.background("WO-2401", measure))
        tiny = MemoryService(self.db.memories, Memory(token_budget=20)).bind(session.job, "leader")
        self.assertIsNone(await tiny.background("WO-2401", measure))
        with patch.object(self.service.retriever, "rank") as rank:
            self.assertIsNone(await session.background("api_key=confidential", measure))
            with self.assertRaises(MemoryValidationError):
                session.recall("api_key=confidential")
            rank.assert_not_called()

    async def test_semantic_tool_and_background_check_ownership_version_and_window(self):
        search = AsyncMock()
        self.service = MemoryService(self.db.memories, Memory(), semantic=search)
        owner = self.begin("one")
        target = owner.remember("轿车停在地库", category="fact", scope="user")
        stale = owner.remember("旧版", key="note", category="fact")
        owner.remember("新版", key="note", category="fact")
        other = self.begin("one", user="bob").remember("他人记录", category="fact")
        temporary = owner.remember("临时提醒", category="temporary")
        search.search.return_value = [
            VectorHit(item["memory_id"], item["version"], 0.9)
            for item in (other, stale, temporary, target, target)
        ]
        session = self.begin("two")
        tools = MemoryTools(session, self.db.load(session.job.conversation_id), self.db)
        recall, _ = tools.build(read_only=True)
        # 模拟目标已移出近期候选窗口，必须按命中 ID 向主库回读。
        candidates = self.db.memories.candidates
        with patch.object(
            self.db.memories, "candidates", side_effect=lambda user, role: candidates(user, role, limit=1),
        ):
            response = await recall.call(query="汽车放哪儿", category="fact", limit=3)
            self.assertEqual([item["content"] for item in json.loads(response.content[0].text)], ["轿车停在地库"])
            search.search.assert_awaited_once_with("alice", "leader", "汽车放哪儿", category="fact", limit=3)
            owner.forget(temporary["memory_id"])
            background = await session.background("汽车放哪儿", AsyncMock(side_effect=len))
            self.assertEqual(background.count("轿车停在地库"), 1)
            self.assertNotIn("他人记录", background)
            self.assertNotIn("新版", background)
            self.assertNotIn("临时提醒", background)
            owner.forget(target["memory_id"])
            self.assertEqual(await session.arecall("汽车放哪儿"), [])

    async def test_semantic_recall_preserves_identifier_guard_fallback_and_cancellation(self):
        search = AsyncMock()
        self.service = MemoryService(self.db.memories, Memory(), semantic=search)
        session = self.begin("one")
        first = session.remember("WO-2401 缺少钢板", category="episode")
        other = session.remember("WO-2402 库存充足", category="episode")
        with self.assertRaises(MemoryValidationError):
            await session.arecall("api_key=confidential")
        self.assertIsNone(await session.background("api_key=confidential", AsyncMock()))
        search.search.assert_not_awaited()
        search.search.return_value = [VectorHit(other["memory_id"], 1, 0.99)]
        expected = session.recall("WO-2401")
        self.assertEqual([item["memory_id"] for item in expected], [first["memory_id"]])
        self.assertEqual(await session.arecall("WO-2401"), expected)
        search.search.side_effect = TimeoutError
        self.assertEqual(await session.arecall("WO-2401"), expected)
        search.search.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await session.arecall("WO-2401")

    async def test_usage_is_per_root_and_version_only_after_authorized_delivery(self):
        owner = self.begin("first")
        usage = self.db.memories.usage
        item = owner.remember("项目进度 alpha", key="a", category="fact", importance=0.5)
        owner.remember("项目进度 bravo", key="b", category="fact", importance=0.56)
        entries = self.db.memories.candidates("alice", "leader")
        original, = [entry for entry in entries if entry.key == "a"]

        def visits():
            return usage.recent("alice", "leader", entries)

        def top(now):
            return self.service.retriever.rank(
                entries, "项目进度", 1, include_defaults=False, usage=visits(), now=now,
            )[0].key

        owner.list_memories()
        self.assertIsNone(await owner.background("alpha", AsyncMock(return_value=5000)))
        usage.record(self.begin("other", "bob").job, entries)
        self.assertEqual(visits(), {})
        owner.recall("alpha")
        await owner.arecall("alpha")
        await owner.background("alpha", AsyncMock(side_effect=len))
        key = (original.memory_id, original.version)
        self.assertEqual(len(visits()[key]), 1)
        self.assertEqual(top(visits()[key][0]), "b")
        self.begin("second").recall("alpha")
        self.assertEqual(len(visits()[key]), 2)
        now = visits()[key][0]
        self.assertEqual(top(now), "a")
        self.assertEqual(top(now + 30 * 86400), "b")
        self.assertEqual(self.db.memories.find("alice", "leader", item["memory_id"]), original)
        owner.remember("项目进度 charlie", key="a", category="fact")
        usage.record(owner.job, [original])
        self.assertEqual(usage.recent("alice", "leader", self.db.memories.candidates("alice", "leader")), {})

    async def test_forget_during_usage_lock_discards_the_old_version(self):
        owner = self.begin("owner")
        reader = self.begin("reader")
        for automatic in (False, True):
            note = owner.remember("清除测试", key="memo")
            with patch.object(self.db.memories.usage, "record",
                              side_effect=lambda *_: owner.forget(note["memory_id"])):
                if automatic:
                    self.assertIsNone(await reader.background("清除测试", AsyncMock(return_value=1)))
                else:
                    self.assertEqual(await reader.arecall("清除测试"), [])

    async def test_usage_ignores_changed_background_and_failure_keeps_local_results(self):
        room = self.begin("editing")
        note = room.remember("临时存放地点", category="temporary")
        usage = self.db.memories.usage
        with patch.object(usage, "recent", side_effect=RuntimeError), patch.object(
            usage, "record", side_effect=RuntimeError,
        ), self.assertLogs("core.features.memory.service", "WARNING"):
            result, = await room.arecall("存放地点")
        self.assertEqual(result["memory_id"], note["memory_id"])

        async def forget_during_count(_):
            room.forget(note["memory_id"])
            return 1

        with patch.object(usage, "record") as record:
            self.assertIsNone(await room.background("存放地点", forget_during_count))
            record.assert_not_called()
