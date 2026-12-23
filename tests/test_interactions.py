"""审批决定、断点与外部写入的恢复边界。"""

import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.message import ToolResultBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, Toolkit

from core.agents.approval import save_approval_copy
from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import MemberMailbox, member_key
from core.domain.jobs import JobConflict
from core.schemas import ApprovalCopy, Decision
from core.session.events import SessionEvents
from service import ConversationService
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class InteractionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.writes = []
        self.open_service()

    def open_service(self):
        self.store = TestStorage(self.path)
        self.addCleanup(self.store.close)
        self.service = ConversationService(self.store, self.configure, entry_name="Leader",
                                           retryable=lambda _: True, wait_for_members=True)
        self.addAsyncCleanup(self.service.shutdown)

    def configure(self, job, bus):
        def publish(item: int) -> str:
            """Publish one document."""
            self.writes.append(item)
            return str(item)

        def respond(messages, tools):
            done = [b for m in messages for b in m.content if isinstance(b, ToolResultBlock) and b.name == "publish"]
            if len(done) < 2:
                return call_tools(tool_call("publish", item=len(done) + 1))
            return text_response("Done")

        if not job.is_member:
            return AgentConfiguration("Leader", "Read", ScriptedModel(lambda *_: text_response("OK")), Toolkit())
        mailbox = MemberMailbox(self.store, bus, job, "Leader", "Editor")
        tools = mailbox.tools()
        permission = PermissionDecision(behavior=PermissionBehavior.ASK, message="?")
        tools.append(FunctionTool(publish, permission=permission))
        return AgentConfiguration("Editor", "Edit", ScriptedModel(respond), Toolkit(tools=tools),
                                  approval_tools=frozenset({"publish"}), mailbox=mailbox)

    async def start(self, session="test"):
        job = self.store.enqueue_message(session, "Publish", "initial")
        leader = self.store.claim_job(job.job_id)
        self.store.send_mail(leader, member_key(session, "Editor"), "Leader", "Edit", "assign")
        self.store.finish_job(leader, "succeeded")
        member = self.store.pending_jobs()[0]
        first = self.store.claim_job(member.job_id)
        await self.service.runtime.run(first)
        return first

    def card(self, session="test"):
        pending = self.service.get_session(session).pending
        self.assertIsNotNone(pending)
        return pending

    async def accept_current(self, approved=True):
        p = self.card()
        return await self.service.decide("test", Decision(
            reply_id=p.reply_id, tool_call_id=p.tool_call_id, approved=approved))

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
        with closing(TestStorage(self.path)) as reader:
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

    async def test_opposing_decisions_on_two_connections(self):
        job = await self.start()
        first = self.card()
        barrier = Barrier(2)

        def submit(value):
            with closing(TestStorage(self.path)) as worker:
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
