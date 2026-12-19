"""连续审批使用真实 AgentScope 状态机、临时库和确定性模型。"""

import asyncio
import sqlite3
from contextlib import closing
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.message import ToolCallState, ToolResultBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, Toolkit

from core.agents.approval import save_approval_copy
from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import REPORT_TOOL, member_key, member_tools
from core.agents.mailbox.tools import report_key
from core.domain.jobs import JobConflict, JobStopped
from core.runtime import SQLiteStorage
from core.schemas import ApprovalCopy, Decision
from core.session.events import SessionEvents
from service import ConversationService
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class InteractionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite3"
        self.writes = []
        self.count = 2
        self.queue_next = False
        self.same_reasoning = False
        self.open_service()

    def open_service(self):
        self.store = SQLiteStorage(self.path)
        self.addCleanup(self.store.close)
        self.service = ConversationService(self.store, self.configure, entry_name="Leader",
                                           retryable=lambda _: True, wait_for_members=True)
        self.addAsyncCleanup(self.service.shutdown)

    def configure(self, job, bus, wake):
        def publish(item: int) -> str:
            """Publish one document."""
            self.writes.append(item)
            return str(item)

        def respond(messages, tools):
            done = [b for m in messages for b in m.content if isinstance(b, ToolResultBlock) and b.name == "publish"]
            if not done and self.same_reasoning:
                return call_tools(tool_call("publish", item=1), tool_call("publish", item=2))
            if len(done) < self.count:
                return call_tools(tool_call("publish", item=len(done) + 1))
            return call_tools(tool_call(REPORT_TOOL, content="Done"))

        if not job.is_member:
            return AgentConfiguration("Leader", "Read", ScriptedModel(lambda *_: text_response("OK")), Toolkit())
        tools = member_tools(self.store, bus, wake, job, "Leader", "Editor")
        permission = PermissionDecision(behavior=PermissionBehavior.ASK, message="?")
        tools.append(FunctionTool(publish, permission=permission))
        return AgentConfiguration("Editor", "Edit", ScriptedModel(respond), Toolkit(tools=tools),
                                  approval_tools=frozenset({"publish"}), required_delivery_key=report_key(job))

    async def start(self, session="test"):
        job = self.store.enqueue_message(session, "Publish", "initial")
        leader = self.store.claim_job(job.job_id)
        self.store.send_mail(leader, member_key(session, "Editor"), "Leader", "Edit", "assign")
        if self.queue_next:
            self.store.send_mail(leader, member_key(session, "Editor"), "Leader", "Later", "next")
        self.store.finish_job(leader, "succeeded")
        member = self.store.pending_jobs()[0]
        first = self.store.claim_job(member.job_id)
        await self.service.runtime.run(first)
        return first

    def card(self, session="test"):
        pending = self.service.get_session(session).pending
        self.assertIsNotNone(pending)
        return pending

    async def test_all_combinations_keep_work_and_separate_calls(self):
        for a, b in product([False, True], repeat=2):
            session = f"test-{a}-{b}"
            self.writes.clear()
            job = await self.start(session)
            first = self.card(session)
            request = Decision(reply_id=first.reply_id, tool_call_id=first.tool_call_id, approved=a, request_id="one")
            one = await self.service.decide(session, request)
            self.assertEqual(one.job_id, job.job_id)
            self.assertNotEqual(one.turn_id, job.turn_id)
            claimed = self.store.claim_job(one.job_id)
            self.assertFalse(self.store.renew_job(job))
            with self.assertRaises(JobStopped):
                self.store.checkpoint_job(job, self.store.load(job.actor_session_key))
            await self.service.runtime.run(claimed)
            second = self.card(session)
            self.assertEqual(first.reply_id, second.reply_id)
            self.assertNotEqual(first.tool_call_id, second.tool_call_id)
            self.assertEqual(await self.service.decide(session, request), one)
            for stale in (request.model_copy(update={"approved": not a}), Decision(reply_id=first.reply_id, approved=b)):
                with self.assertRaises(JobConflict):
                    await self.service.decide(session, stale)
            two = await self.service.decide(session, Decision(
                reply_id=second.reply_id, tool_call_id=second.tool_call_id, approved=b))
            self.assertEqual(two.job_id, job.job_id)
            self.assertNotEqual(one.turn_id, two.turn_id)
            await self.service.runtime.run(self.store.claim_job(two.job_id))
            self.assertEqual(self.writes, [i for i, ok in enumerate((a, b), 1) if ok])
            report, = self.store.pending_jobs()
            await self.service.runtime.run(self.store.claim_job(report.job_id))
            self.assertEqual(self.store.get_job(job.root_job_id).status, "succeeded")
            self.assertEqual(len(self.store.children(job)), 3)
            self.assertEqual(len(self.store.interactions.for_job(job.job_id)), 2)
            events = self.store.history.events(job.root_job_id, 0, 100)
            self.assertEqual(sum(e.kind == "decision" for e in events), 2)
            self.assertEqual(sum(e.kind == "report" for e in events), 1)
            self.assertEqual(len(report.payload["report"]["outcomes"]), 2)

    async def accept_current(self, approved=True):
        p = self.card()
        return await self.service.decide("test", Decision(
            reply_id=p.reply_id, tool_call_id=p.tool_call_id, approved=approved))

    async def test_external_timeout_stops_before_another_approval(self):
        class LostReceipt(list):
            def append(self, item):
                super().append(item)
                raise TimeoutError("response lost")

        self.writes = LostReceipt()
        job = await self.start()
        approved = await self.accept_current()
        await self.service.runtime.run(self.store.claim_job(approved.job_id))

        root = self.store.get_job(job.root_job_id)
        self.assertEqual(root.status, "interrupted")
        self.assertIn("结果未知", root.last_error)
        self.assertIsNone(self.service.get_session("test").pending)
        self.assertEqual(self.store.pending_jobs(), [])
        self.assertEqual(self.writes, [1])

    async def test_decision_and_job_requeue_roll_back_with_history(self):
        job = await self.start()
        card = self.card()
        record = self.store.history.record

        def fail_after_write(*args, **kwargs):
            record(*args, **kwargs)
            raise RuntimeError("history unavailable")

        def approve():
            return self.store.enqueue_decision(
                "test", card.reply_id, True, "decision-1", tool_call_id=card.tool_call_id,
            )

        with patch.object(self.store.history, "record", fail_after_write):
            with self.assertRaisesRegex(RuntimeError, "history unavailable"):
                approve()
        with closing(SQLiteStorage(self.path)) as reader:
            waiting = reader.get_job(job.job_id)
            self.assertEqual((waiting.status, waiting.turn_id), ("waiting_approval", job.turn_id))
            interaction, = reader.interactions.for_job(job.job_id)
            self.assertEqual(interaction.status, "pending")
            self.assertFalse(any(e.kind == "decision" for e in reader.history.events(job.root_job_id, 0, 100)))
        self.assertEqual(self.card(), card)
        accepted = approve()
        self.assertEqual(accepted.turn_id, approve().turn_id)
        await self.service.runtime.run(self.store.claim_job(accepted.job_id))
        self.assertEqual(self.writes, [1])
        self.assertNotEqual(self.card().tool_call_id, card.tool_call_id)

    async def test_restart_at_second_pause_and_late_card(self):
        job = await self.start()
        first = self.card()
        one = await self.accept_current()
        await self.service.runtime.run(self.store.claim_job(one.job_id))
        second = self.card()
        await self.service.shutdown()
        self.open_service()
        self.assertEqual(self.card(), second)
        events = SessionEvents("Leader", lambda _: {"pending": second.model_dump()}, None)
        self.assertIsNone(events._reconcile("test", {"type": "approval", "data": first.model_dump()}))
        self.assertIsNotNone(events._reconcile("test", {"type": "approval", "data": second.model_dump()}))
        save_approval_copy(self.store, job, first.reply_id, first.tool_call_id,
                           ApprovalCopy(title="旧审批", summary="迟到的说明"))
        self.assertNotEqual(self.card().title, "旧审批")
        two = await self.accept_current(False)
        self.assertIsNone(self.service.get_session("test").pending)
        await self.service.runtime.run(self.store.claim_job(two.job_id))
        self.assertEqual(self.writes, [1])
        self.assertEqual(self.store.get_job(job.job_id).status, "succeeded")

    async def test_cancel_second_pause_preserves_first_write(self):
        job = await self.start()
        one = await self.accept_current()
        await self.service.runtime.run(self.store.claim_job(one.job_id))
        await self.service.cancel("test", job.root_job_id)
        self.assertEqual([i.status for i in self.store.interactions.for_job(job.job_id)], ["resolved", "cancelled"])
        self.assertEqual(self.writes, [1])
        self.assertIsNone(self.service.get_session("test").pending)
        self.assertFalse(self.store.load(job.actor_session_key).has_awaiting_tool_calls())
        self.store.enqueue_message("test", "new work", "new")

    async def test_four_pauses_do_not_consume_fault_retries_or_let_other_work_cut_in(self):
        self.count = 4
        self.queue_next = True
        job = await self.start()
        for i in range(4):
            receipt = await self.accept_current()
            other, = [j for j in self.store.pending_jobs() if j.job_id != job.job_id]
            with closing(SQLiteStorage(self.path)) as other_worker:
                self.assertIsNone(other_worker.claim_job(other.job_id))
            claimed = self.store.claim_job(receipt.job_id)
            self.assertEqual(claimed.attempts, 1)
            await self.service.runtime.run(claimed)
        self.assertEqual(self.writes, [1, 2, 3, 4])
        self.assertIsNotNone(self.store.claim_job(other.job_id))

    async def test_existing_database_preserves_an_open_approval(self):
        job = await self.start()
        first = self.card()
        await self.service.shutdown()
        # 在测试库还原上一版结构，留下快照、原信、事件和旧的审批索引。
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                DROP TABLE interactions;
                ALTER TABLE jobs DROP COLUMN resume_kind;
                CREATE UNIQUE INDEX ix_decision_reply ON jobs(conversation_id, reply_id) WHERE kind='decision';
            """)
        self.open_service()
        self.assertEqual(self.card(), first)
        await self.accept_current(False)
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertNotEqual(self.card().tool_call_id, first.tool_call_id)
        await self.accept_current()
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertEqual(self.writes, [2])
        self.assertEqual(len(self.store.interactions.for_job(job.job_id)), 2)
        self.assertEqual(sum(e.kind == "assignment" for e in self.store.history.events(job.root_job_id, 0, 100)), 1)

    async def test_changed_parameters_cannot_use_existing_decision(self):
        job = await self.start()
        state = self.store.load(job.actor_session_key)
        call, = state.get_awaiting_tool_calls()
        call.input = '{"item": 99}'
        self.store.save(state)
        with self.assertRaises(JobConflict):
            await self.accept_current()
        self.assertEqual(self.store.get_job(job.job_id).status, "waiting_approval")
        self.assertEqual(self.writes, [])

    async def test_unknown_external_effect_is_not_retried(self):
        job = await self.start()
        await self.accept_current()
        claim = self.store.claim_job(job.job_id)
        self.assertTrue(self.store.begin_external(claim))
        self.writes.append(1)
        self.store.recover_jobs(now=time() + 1000)
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertEqual(self.store.get_job(job.job_id).status, "interrupted")
        self.assertIn("结果未知", self.store.get_job(job.job_id).last_error)
        self.assertEqual(self.writes, [1])
        self.assertIsNone(self.service.get_session("test").pending)

    async def test_same_model_message_asks_for_two_approvals(self):
        self.same_reasoning = True
        job = await self.start()
        first = self.card()
        await self.accept_current(False)
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        second = self.card()
        self.assertEqual(first.reply_id, second.reply_id)
        self.assertNotEqual(first.tool_call_id, second.tool_call_id)
        await self.accept_current()
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertEqual(self.writes, [2])

    async def test_crash_after_first_checkpoint_before_second_permission_check(self):
        self.same_reasoning = True
        job = await self.start()
        await self.accept_current()
        claimed = self.store.claim_job(job.job_id)
        self.assertTrue(self.store.begin_external(claimed))
        state = self.store.load(job.actor_session_key)
        a, b = state.get_reply_message().get_content_blocks("tool_call")
        self.assertEqual(b.state, ToolCallState.PENDING)
        self.writes.append(1)
        a.state = ToolCallState.FINISHED
        state.append_context("Editor", [ToolResultBlock(
            id=a.id, name=a.name, output="1", state=ToolResultState.SUCCESS,
        )])
        self.store.checkpoint_job(claimed, state)
        self.store.recover_jobs(now=time() + 1000)
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertEqual(self.card().tool_call_id, b.id)
        await self.accept_current()
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertEqual(self.writes, [1, 2])
        self.assertEqual(self.store.get_job(job.job_id).status, "succeeded")

    async def test_opposing_decisions_on_two_connections(self):
        job = await self.start()
        first = self.card()
        barrier = Barrier(2)

        def submit(value):
            with closing(SQLiteStorage(self.path)) as worker:
                barrier.wait(timeout=5)
                try:
                    return worker.enqueue_decision("test", first.reply_id, value, str(value),
                                                   tool_call_id=first.tool_call_id)
                except JobConflict:
                    return None

        results = await asyncio.gather(*(asyncio.to_thread(submit, value) for value in (True, False)))
        self.assertEqual(sum(r is not None for r in results), 1)
        accepted, = self.store.interactions.for_job(job.job_id)
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        self.assertEqual(self.writes, [1] if accepted.response["approved"] else [])
        self.assertNotEqual(self.card().tool_call_id, first.tool_call_id)
