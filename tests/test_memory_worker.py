"""用临时数据库和脚本模型验证异步提取、隔离与失败恢复。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agentscope.message import ToolCallState
from agentscope.state import AgentState

from core.domain.identity import MemberIdentity, conversation_key, member_key
from core.domain.memory import MAX_CANDIDATES, Memory
from core.domain.outcomes import ExecutionOutcome, MemberReport, Resolution
from core.memory import MemoryService
from core.runtime.memory_worker import MemoryWorker
from tests.model_fixtures import ScriptedModel, call_tools, tool_call
from tests.support.postgres import TestStorage


class SelectionModel(ScriptedModel):
    def __init__(self):
        super().__init__(lambda *_: None)
        self.items = []
        self.inputs = []

    async def __call__(self, messages, *, tools, **kwargs):
        self.inputs.append((
            [m.get_text_content() for m in messages if m.role == "user"],
            [tool["function"]["name"] for tool in tools],
        ))
        return call_tools(tool_call("GenerateStructuredOutput", items=self.items))


class MemoryWorkerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(TestStorage(Path(directory) / "memory.db")))
        self.queue = self.store.memories
        self.queue.configure_extraction(True)
        self.model = SelectionModel()
        self.worker = MemoryWorker(self.store, self.model, MemoryService(self.queue, Memory()))
        self.addAsyncCleanup(self.worker.shutdown)
        self.room = conversation_key("alice", "chat")

    def begin(self, text):
        incoming = self.store.enqueue_message(self.room, text, None)
        return self.store.claim_job(incoming.job_id)

    def finish(self, text="Review"):
        job = self.begin(text)
        self.store.finish_job(job, "succeeded")
        return job.root_job_id

    async def test_only_verbatim_user_text_and_current_clarification_are_selected(self):
        job = self.begin("Prepare a summary")
        state = AgentState(session_id=self.room, reply_id="reply")
        call = tool_call("ask_user", question="Assistant-only question")
        call.state = ToolCallState.SUBMITTED
        state.append_context("Leader", [call])
        self.store.finish_job(job, "waiting_user_input", state)
        self.assertFalse(await self.worker.run_once())
        self.store.enqueue_answer(job, {"tool_call_id": call.id, "answer": "I prefer compact tables."}, None)
        self.store.finish_job(self.store.claim_job(job.job_id), "succeeded")
        self.model.items = [
            dict(source=1, key="Format", content="I prefer compact tables.", category="preference"),
            dict(source=0, key="wrong source", content="compact tables", category="fact"),
            dict(source=-1, key="bad index", content="compact", category="fact"),
            dict(source=0, key="invention", content="Invented", category="fact"),
            dict(source=0, key="token=secret", content="summary", category="fact"),
        ]
        self.assertTrue(await self.worker.run_once())
        self.assertFalse(await self.worker.run_once())
        (messages, tools), = self.model.inputs
        self.assertEqual(json.loads(messages[0]), ["Prepare a summary", "I prefer compact tables."])
        self.assertEqual(tools, ["GenerateStructuredOutput"])
        item, = self.queue.candidates("alice", "editor")
        self.assertEqual((item.role_id, item.key, item.content), ("", "format", "I prefer compact tables."))
        self.assertFalse(item.explicit)
        self.assertEqual(item.source_root_id, job.root_job_id)
        self.assertEqual(self.queue.candidates("bob", "leader"), [])

    async def test_sensitive_requests_and_failed_roots_never_reach_extractor(self):
        self.store.finish_job(self.begin("Failed"), "failed")
        self.assertFalse(await self.worker.run_once())
        self.finish("password=never-forward")
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.model.inputs, [])
        self.assertEqual(self.queue.candidates("alice", "leader"), [])

    def send_report(self, report, *, proof=None, acknowledge=True):
        leader = self.begin("Review")
        actor = member_key(self.room, "Reviewer")
        self.store.send_mail(leader, actor, "Leader", "Private assignment", "assign:Reviewer")
        self.store.finish_job(leader, "succeeded")
        member = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.store.send_mail(
            member, self.room, "Reviewer", "Untrusted report", "report:" + member.job_id,
            final_delivery=True, report=report, resolution=proof,
        )
        self.store.finish_job(member, "succeeded")
        recipient = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        if acknowledge:
            self.store.bind_input(recipient, self.store.load(self.room), [recipient.inbox_seq])
        self.store.finish_job(recipient, "succeeded")

    async def test_verified_episodes_belong_only_to_sender_and_recipient(self):
        self.store.bind_roles((MemberIdentity("edit", "Reviewer", "Reviewer"),))
        self.send_report(MemberReport.from_outcomes([
            ExecutionOutcome(state="succeeded", detail="Report v1 published"),
            ExecutionOutcome(state="unconfirmed", detail="Unverified"),
            ExecutionOutcome(state="rejected", detail="Rejected"),
            ExecutionOutcome(state="succeeded", detail="token=secret"),
        ]))
        self.send_report(MemberReport.deliver("Untrusted summary"))
        self.send_report(MemberReport.from_outcome(ExecutionOutcome(state="succeeded", detail="Unseen")),
                         acknowledge=False)
        self.send_report(MemberReport.deliver("Untrusted"), proof=Resolution(
            status="no_change", call_id="verify", result="Report v2 already present",
        ))
        for _ in range(4):
            self.assertTrue(await self.worker.run_once())
        for role in ("leader", "edit"):
            entries = self.queue.candidates("alice", role)
            self.assertEqual(len(entries), 2)
            self.assertTrue(all(e.role_id == role and e.category == "episode" and e.expires_at for e in entries))
            self.assertEqual({e.content for e in entries}, {
                "历史记录（操作成功）。Report v1 published", "历史核验已满足目标。Report v2 already present",
            })
        self.assertEqual(self.queue.candidates("alice", "other"), [])
        for messages, _ in self.model.inputs:
            self.assertEqual(json.loads(messages[0]), ["Review"])

    async def test_verified_batch_caps_candidates_before_calling_user_selector(self):
        self.store.bind_roles((MemberIdentity("edit", "Reviewer", "Reviewer"),))
        self.send_report(MemberReport.from_outcomes([
            ExecutionOutcome(state="succeeded", detail=f"Report {n}") for n in range(MAX_CANDIDATES)
        ]))
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.model.inputs, [])
        entries = [item for role in ("leader", "edit") for item in self.queue.candidates("alice", role)]
        self.assertEqual(len(entries), MAX_CANDIDATES)
        self.assertFalse(any(not item.role_id for item in entries))

    async def test_timeout_cancels_inference_without_holding_database_transaction(self):
        self.finish()
        interrupted = asyncio.Event()

        async def stall(*args, **kwargs):
            self.assertFalse(self.store._database.in_transaction)
            try:
                await asyncio.Event().wait()
            finally:
                interrupted.set()

        with patch("core.runtime.memory_worker.EXTRACTION_TIMEOUT", 0.01), patch(
            "core.agents.memory_extractor.StatelessAgent.run", side_effect=stall,
        ):
            self.assertTrue(await asyncio.wait_for(self.worker.run_once(), 2))
        self.assertTrue(interrupted.is_set())
        self.assertEqual(self.queue.candidates("alice", "leader"), [])
        self.assertEqual(self.store._db.execute("SELECT failure FROM memory_extractions").fetchone()["failure"], "timeout")

    async def test_shutdown_releases_lease_without_spending_a_retry(self):
        root = self.finish()
        started = asyncio.Event()

        async def wait_for_model(root_id):
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.worker, "_extractor") as extractor:
            extractor.extract = wait_for_model
            self.worker.start()
            self.worker.start()
            await asyncio.wait_for(started.wait(), timeout=5)
            self.assertIsNone(self.queue.claim())
            self.assertIsNone(self.store.active_root(self.room))
            await self.worker.shutdown()
        ticket = self.queue.claim()
        self.assertEqual((ticket.root_id, ticket.attempts), (root, 1))
        self.queue.release(ticket)
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.store.get_job(root).status, "succeeded")

    async def test_errors_do_not_leak_or_change_foreground_success(self):
        for reason in ("model", "storage"):
            root = self.finish()
            with patch.object(self.worker, "_extractor") as extractor:
                extractor.extract = AsyncMock(return_value=[])
                if reason == "storage":
                    with patch.object(self.queue, "complete", side_effect=RuntimeError("private detail")):
                        await self.worker.run_once()
                else:
                    extractor.extract.side_effect = RuntimeError("private")
                    await self.worker.run_once()
            row = self.store._db.execute(
                "SELECT status, failure FROM memory_extractions WHERE root_id=%s", (root,),
            ).fetchone()
            self.assertEqual((row["status"], row["failure"]), ("queued", reason))
            self.assertEqual(self.store.get_job(root).status, "succeeded")
