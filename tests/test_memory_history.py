"""历史只通过 Leader 工具按需查询，不流入长期记忆、自动背景或下一轮历史。"""

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agentscope.message import AssistantMsg, TextBlock, ToolCallState, ToolResultBlock, ToolResultState
from agentscope.types import ReplyFinishedReason

from core import Memory, create_team_service
from core.agents.tools.memory import MemoryTools
from core.domain.identity import conversation_key
from core.domain.memory import MemoryValidationError
from core.domain.memory_history import HistoryPassage
from core.domain.memory_index import VectorHit
from core.domain.plan import PlanError
from core.memory import MemoryService
from core.team.strategies.analysis import analysis_schema
from core.team.strategies.plan import PlanDraft
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage, connect


class MemoryHistoryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = self.enterContext(closing(TestStorage(Path(folder) / "history")))
        self.history = self.db.memories.history
        self.config = Memory(history=True, auto_extract=False)
        self.answers = iter([
            text_response("先核实图纸。" + "检查紧固件。" * 148 + "最后复核油压。"),
            call_tools(tool_call("search_history", query="油压")), text_response("上次建议复核油压。"),
        ])
        self.team = create_team_service(
            self.db, ScriptedModel(lambda *_: next(self.answers)), memory=self.config,
        )
        self.addAsyncCleanup(self.team.shutdown)

    async def ask(self, room, text):
        job = await self.team.submit(conversation_key("alice", room), text)
        await self.team.runtime.run(self.db.claim_job(job.job_id))
        self.assertEqual(self.db.get_job(job.root_job_id).status, "succeeded")
        return job.root_job_id

    def session(self, semantic):
        job = self.db.enqueue_message(conversation_key("alice", "other"), "query", None)
        service = MemoryService(self.db.memories, self.config, semantic=semantic)
        return service.bind(self.db.claim_job(job.job_id), "leader")

    async def test_explicit_recall_cites_best_part_and_cannot_reindex_itself(self):
        root = await self.ask("first", "请给出检修建议")
        search = AsyncMock()
        search.search.side_effect = TimeoutError
        session = self.session(search)
        citation, = await session.search_history("油压")
        self.assertEqual((citation["root_job_id"], citation["session_id"], citation["part"]), (root, "first", 2))
        self.assertIn("油压", citation["answer_excerpt"])
        self.assertEqual(await session.arecall("油压"), [])
        self.assertIsNone(await session.background("油压", AsyncMock(side_effect=len)))
        self.db.memories.configure_extraction(True)
        replay = await self.ask("third", "回顾其他会话中的油压建议")
        self.assertIsNone(self.db.memories.claim())
        self.assertEqual({item.root_id for item in self.history.candidates("alice", "other")}, {root})
        events = self.team.tasks.history(conversation_key("alice", "third"), replay)
        self.assertNotIn("最后复核油压", str(events))

    async def test_role_scope_and_plan_query_contract(self):
        await self.ask("first", "请给出检修建议")
        first, second = self.history.candidates("alice", "other")
        semantic = AsyncMock()
        semantic.search.return_value = [
            VectorHit("missing", 1, 1), VectorHit(first.memory_id, 1, .75), VectorHit(second.memory_id, 1, .95),
        ]
        session = self.session(semantic)
        tools = MemoryTools(session, self.db.load(session.job.conversation_id), self.db).build(read_only=True)
        history, = [tool for tool in tools if tool.name == "search_history"]
        result = await history.call(query="液压系统")
        citation, = json.loads(result.content[0].text)
        self.assertEqual(citation["part"], 2)
        semantic.search.assert_awaited_once_with("alice", "leader", "液压系统", category="history", limit=3)
        with self.assertRaises(MemoryValidationError):
            await session.search_history("api_key=confidential")
        for other in (replace(session, role_id="expert"), replace(session, job=replace(session.job, kind="assistance"))):
            with self.assertRaises(MemoryValidationError):
                await other.search_history("液压系统")
            tools = MemoryTools(other, self.db.load(session.job.conversation_id), self.db).build(read_only=True)
            self.assertNotIn("search_history", [tool.name for tool in tools])
        schema = analysis_schema(PlanDraft, frozenset({"recall", "search_history", "list_memories"}))
        decision = schema(action="search_history", arguments={"query": "液压系统"})
        call = decision.arguments.call(decision.action, {"search_history"})
        self.assertEqual(call.content[0].name, "search_history")
        invalid = schema(action="search_history", arguments={"query": "液压系统", "limit": 6})
        with self.assertRaises(PlanError):
            invalid.arguments.call(invalid.action, {"search_history"})


class HistoryProjectionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = self.enterContext(closing(TestStorage(Path(directory) / "projection")))
        self.history = self.db.memories.history
        self.queue = self.db.memories.index_queue
        self.team = create_team_service(self.db, ScriptedModel(lambda *_: text_response(self.reply)),
                                        memory=Memory(auto_extract=False))
        self.addAsyncCleanup(self.team.shutdown)

    async def ask(self, question, reply, user="alice"):
        self.reply = reply
        job = await self.team.submit(conversation_key(user, "source"), question)
        await self.team.runtime.run(self.db.claim_job(job.job_id))
        self.assertEqual(self.db.get_job(job.root_job_id).status, "succeeded")
        return job.root_job_id

    def test_only_authenticated_successful_leader_tail_is_searchable(self):
        self.history.configure(enabled=True, days=90, backfill=False)
        room = conversation_key("alice", "source")
        unfinished = (ReplyFinishedReason.ERROR, ReplyFinishedReason.LENGTH, ReplyFinishedReason.INTERRUPTED)
        for mode in ("failed", "wrong-job", "draft-only", "pending", *unfinished, "final"):
            request = self.db.enqueue_message(room, mode, None)
            job = self.db.claim_job(request.job_id)
            state = self.db.load(room)
            call = tool_call("read_file", path="private")
            blocks = [TextBlock(text="仅供执行的草稿"), call]
            if mode != "pending":
                call.state = ToolCallState.FINISHED
                blocks.append(ToolResultBlock(id=call.id, name=call.name, output="OK", state=ToolResultState.SUCCESS))
            if mode != "draft-only":
                blocks.append(TextBlock(text="正式答复"))
            state.context.append(AssistantMsg(
                "Leader", blocks, finished_reason=mode if mode in unfinished else None,
                metadata={"root_job_id": job.root_job_id, "job_id": "unrelated" if mode == "wrong-job" else job.job_id},
            ))
            self.db.finish_job(job, "failed" if mode == "failed" else "succeeded", state)
        result, = self.history.candidates("alice", "other")
        self.assertEqual((result.question, result.answer), ("final", "正式答复"))

    async def test_opt_in_backfill_segments_restart_and_expiration(self):
        root = await self.ask("工作建议", "第一段" * 260 + "第二段" * 30)
        self.history.configure(enabled=True, days=90, backfill=False)
        self.assertEqual(self.history.candidates("alice", "other"), [])
        await self.ask("不应收录", "结论" * 405 + " password=test")
        self.queue.configure("old-target")
        self.history.configure(enabled=True, days=90, backfill=True)
        self.history.configure(enabled=True, days=90, backfill=True)
        first, last = self.history.candidates("alice", "other")
        self.assertEqual((first.root_id, first.part, last.part), (root, 1, 2))
        self.assertTrue(last.answer.endswith("第二段"))
        self.assertIsNone(self.history.find("bob", "other", first.memory_id))
        self.assertIsNone(self.history.find("alice", "source", first.memory_id))
        self.history.configure(enabled=False, days=90, backfill=False)
        self.assertIsNone(self.queue.claim())
        self.history.configure(enabled=True, days=90, backfill=False)
        for _ in range(2):
            ticket = self.queue.claim()
            self.assertIsInstance(ticket.entry, HistoryPassage)
            self.assertTrue(self.queue.complete(ticket))
        self.assertIsNone(self.queue.claim())
        with patch("core.adapters.postgres.memory_history.time", return_value=first.expires_at):
            self.assertEqual(self.history.candidates("alice", "other"), [])
            self.history.expire()
            self.history.configure(enabled=True, days=90, backfill=True)
            self.assertIsNone(self.queue.claim().entry)

    async def test_extending_retention_after_cleanup_does_not_revive_a_source(self):
        self.history.configure(enabled=True, days=1, backfill=False)
        await self.ask("短期问答", "两天后无法恢复")
        item, = self.history.candidates("alice", "other")
        with patch("core.adapters.postgres.memory_history.time", return_value=item.created_at + 2 * 86400):
            self.history.expire()
            self.history.configure(enabled=True, days=90, backfill=True)
            self.assertEqual(self.history.candidates("alice", "other"), [])

    async def test_legacy_forget_fence_keeps_pre_upgrade_sources_out_of_backfill(self):
        await self.ask("升级前的旧请求", "不能恢复的内容")
        with connect(self.db.path) as db:
            db.execute("""
                INSERT INTO memory_forgetting(user_id, role_id, topic_hash, content_hash, through_seq)
                SELECT 'alice', '', 'old-topic', 'old-hash', MAX(seq) FROM execution_events
            """)
        later = await self.ask("后续请求", "仍可回填")
        self.history.configure(enabled=True, days=90, backfill=True)
        self.assertEqual([item.root_id for item in self.history.candidates("alice", "other")], [later])

    async def test_forget_only_retires_matching_conversations_and_blocks_reimport(self):
        await self.ask("回填旧轮次", "分析方案是先检查库存。")
        self.history.configure(enabled=True, days=90, backfill=False)
        await self.ask("建议", "建议 先检查库存。")
        await self.ask("建议", "建议 先检查库存。", user="bob")
        kept = await self.ask("天气", "晴天")
        job = self.db.enqueue_message(conversation_key("alice", "save"), "请记住", None)
        owner = MemoryService(self.db.memories, Memory()).bind(self.db.claim_job(job.job_id), "leader")
        entry = owner.remember("先检查库存")
        await self.ask("引用来源", "依据 " + entry["memory_id"])
        owner.forget(entry["memory_id"])
        self.history.configure(enabled=True, days=90, backfill=True)
        self.assertEqual([item.root_id for item in self.history.candidates("alice", "other")], [kept])
        self.assertEqual(len(self.history.candidates("bob", "other")), 1)
