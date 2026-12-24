"""用实际审批事务和脚本模型验证跨主题修订、隔离及异步判别期间的并发变化。"""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from core import Memory, create_team_service
from core.contracts.identity import conversation_key
from core.features.memory.agents.extractor import MemoryExtractor
from core.features.memory.conflicts import MemoryConflicts
from core.features.memory.models import MemoryValidationError, VectorHit
from core.features.memory.service import MemoryService
from tests.support.model import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class ReviewModel(ScriptedModel):
    def __init__(self):
        self.comparisons = []
        self.action = call_tools(tool_call("remember", content="以后只用分点", key="bullet", scope="user"))
        super().__init__(self.answer)

    def answer(self, *_):
        action, self.action = self.action, None
        return action or text_response("完成")

    async def __call__(self, messages, *, tools, **kwargs):
        if len(tools) == 1 and tools[0]["function"]["name"] == "GenerateStructuredOutput":
            fields = tools[0]["function"]["parameters"]["properties"]
            if "relations" in fields:
                payload, = [m.get_text_content() for m in messages if '"candidates"' in m.get_text_content()]
                self.comparisons.append(json.loads(payload))
                return call_tools(tool_call("GenerateStructuredOutput", relations=["conflict"]))
            if "items" in fields:
                return call_tools(tool_call("GenerateStructuredOutput", items=[
                    {"source": 0, "key": "bullet", "category": "preference", "content": "以后只用分点"},
                ]))
        return await super().__call__(messages, tools=tools, **kwargs)


class MemoryConflictTests(IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "conflict"
        self.db = self.enterContext(closing(TestStorage(path)))
        self.store = self.db.memories
        self.service = MemoryService(self.store, Memory())
        self.owner = self.begin("old")
        self.first = self.owner.remember("报告用表格", scope="user", key="format")

    def begin(self, session, user="alice", text="query"):
        job = self.db.enqueue_message(conversation_key(user, session), text, None)
        return self.service.bind(self.db.claim_job(job.job_id), "leader")

    async def test_cross_key_replacement_requires_current_approval_and_preserves_identity(self):
        self.owner.remember("只供 Leader 看", key="private")
        self.owner.remember("只是事实", scope="user", category="fact")
        self.begin("old", "bob").remember("其他用户", scope="user")
        for decision in ("reject", "stale", "approve"):
            with self.subTest(decision=decision):
                model = ReviewModel()
                team = create_team_service(self.db, model, memory=Memory(auto_extract=False, auto_recall=False))
                self.addAsyncCleanup(team.shutdown)
                room = conversation_key("alice", decision)
                task = await team.submit(room, "更改记录")
                await team.runtime.run(self.db.claim_job(task.job_id))
                preview = team.get(room).pending
                self.assertIn("冲突", preview.plans[0])
                self.assertIn("以后只用分点", preview.plans[0])
                old = self.store.current("alice", "", "format")
                self.assertIn(old.content, preview.plans[0])
                if decision == "stale":
                    self.owner.remember("报告用表格和图", scope="user", key="format")
                respond = team.interactions.reject if decision == "reject" else team.interactions.approve
                answer = await respond(room, preview.reply_id, tool_call_id=preview.tool_call_id)
                await team.runtime.run(self.db.claim_job(answer.job_id))
                check, = model.comparisons
                self.assertEqual(check["candidates"], [{"key": "format", "content": old.content}])
                current = self.store.current("alice", "", "format")
                expected = {"reject": "报告用表格", "stale": "报告用表格和图", "approve": "以后只用分点"}
                self.assertEqual(current.content, expected[decision])
                self.assertEqual(current.memory_id, self.first["memory_id"])
                self.assertIsNone(self.store.current("alice", "", "bullet"))

    async def test_automatic_conflict_is_skipped_and_unrelated_draft_is_version_guarded(self):
        self.store.configure_extraction(True)
        incoming = self.begin("new", text="以后只用分点")
        self.db.finish_job(incoming.job, "succeeded")
        ticket = self.store.claim()
        judge = AsyncMock()
        memory = MemoryService(self.store, Memory(), conflicts=judge)
        extractor = MemoryExtractor(self.db, ReviewModel(), memory)
        judge.judge.return_value = ["conflict"]
        self.assertEqual(await extractor.extract(ticket.root_id), [])
        judge.judge.return_value = ["independent"]
        candidate, = await extractor.extract(ticket.root_id)
        self.assertIsNotNone(candidate.scope_stamp)
        self.owner.remember("新的约定", key="other", scope="user")
        self.assertTrue(self.store.complete(ticket, [candidate]))
        self.assertIsNone(self.store.current("alice", "", "bullet"))

    async def test_similarity_is_not_authority_and_ambiguous_decisions_fail_closed(self):
        judge, semantic = AsyncMock(), AsyncMock()
        semantic.search.return_value = [VectorHit(self.first["memory_id"], 1, .99)]
        review = MemoryConflicts(MemoryService(self.store, Memory(), semantic=semantic, conflicts=judge))
        draft = self.owner.draft_remember("数字统一使用两位小数", scope="user")
        judge.judge.return_value = ["independent"]
        self.assertIsNone((await review.review("alice", draft)).target_id)
        duplicate = self.owner.draft_remember("报告用表格", key="another", scope="user")
        self.assertEqual((await review.review("alice", duplicate)).relation, "duplicate")
        judge.judge.return_value = ["uncertain"]
        with self.assertRaises(MemoryValidationError):
            await review.review("alice", draft)
        second = self.owner.remember("另一种约定", scope="user")
        semantic.search.return_value.append(VectorHit(second["memory_id"], 1, .99))
        judge.judge.return_value = ["conflict", "conflict"]
        with self.assertRaises(MemoryValidationError):
            await review.review("alice", draft)
        self.assertEqual(len(judge.judge.await_args.args[1]), 2)
        judge.judge.side_effect = TimeoutError
        with self.assertRaises(MemoryValidationError):
            await review.review("alice", draft)
