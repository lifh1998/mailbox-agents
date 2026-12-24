"""用独立 PostgreSQL 连接验证信箱交接、角色领取及故障恢复。"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from agentscope.message import AssistantMsg, ToolCallState, ToolResultBlock, ToolResultState, UserMsg

from core import AgentRole, AgentScopeSessionManager, MemberRegistration, create_team_service
from core.contracts.identity import member_key
from core.contracts.jobs import JobConflict, JobStopped
from core.contracts.outcomes import ExecutionOutcome, MemberReport
from core.features.mailbox.batching import MAX_REPLY_WAIT_SECONDS, ReplyBatch
from core.features.mailbox.coordination import DelegationPolicy, ExecutionContext
from core.features.mailbox.tools import MemberMailbox, report_key
from core.features.workspace.models import ArtifactError
from core.sdk.state import tag_reply
from tests.support.model import ScriptedModel, text_response, tool_call
from tests.support.postgres import TestStorage


class MailboxTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "mailbox"
        self.store = self.enterContext(closing(TestStorage(self.path)))

    def test_concurrent_requests_share_one_receipt_and_reject_competing_work(self):
        ready = Barrier(2, timeout=10)

        def submit():
            with closing(TestStorage(self.path)) as store:
                ready.wait()
                return store.enqueue_message("room", "check", "request", "auto")

        with ThreadPoolExecutor(max_workers=2) as pool:
            one, two = [pool.submit(submit) for _ in range(2)]
            self.assertEqual(one.result(), two.result())
        self.assertEqual(len(self.store.session_jobs("room", roots=True)), 1)
        self.assertEqual(self.store.pending_jobs(), [one.result()])
        with self.assertRaises(JobConflict):
            self.store.enqueue_message("room", "changed", "request", "auto")
        with self.assertRaises(JobConflict):
            self.store.enqueue_message("room", "competing", "different", "plan")

    def test_delivery_and_acknowledgement_are_atomic_and_idempotent(self):
        db = self.store
        leader = db.claim_job(db.enqueue_message("room", "check", None).job_id)
        args = (leader, member_key("room", "Reader"), "Leader", "read", "assign:reader")
        # 历史记录写入是投递事务的末尾。失败时信件和收件执行项都要回滚。
        with patch.object(db.history, "record", side_effect=RuntimeError("lost log")):
            with self.assertRaises(RuntimeError):
                db.send_mail(*args)
        self.assertFalse(db.has_delivery(leader, "assign:reader"))
        self.assertEqual(db.pending_jobs(), [])
        self.assertTrue(db.send_mail(*args))
        self.assertFalse(db.send_mail(*args))
        db.finish_job(leader, "succeeded")
        pending, = db.pending_jobs()
        reader = db.claim_job(pending.job_id)
        state = db.load(reader.actor_session_key)
        state.context.append(UserMsg("user", "read"))
        # 模拟快照和签收均已写入、事务还没有提交时中断。
        with patch.object(db.history, "received", side_effect=RuntimeError("lost ack")):
            with self.assertRaises(RuntimeError):
                db.bind_input(reader, state, [reader.inbox_seq])
        self.assertFalse(db.get_job(reader.job_id).input_bound)
        self.assertFalse(db.load(reader.actor_session_key).context)
        self.assertEqual(len(db.unread_mail(reader)), 1)
        db.bind_input(reader, state, [reader.inbox_seq])
        with closing(TestStorage(self.path)) as other:
            bound = other.get_job(reader.job_id)
            self.assertTrue(bound.input_bound)
            self.assertEqual(other.unread_mail(bound), [])
            saved, = other.load(reader.actor_session_key).context
            self.assertEqual(saved.get_text_content(), "read")

    def test_expired_worker_cannot_overwrite_successor(self):
        owner = self.store
        task = owner.enqueue_message("room", "check", None)
        active = owner.claim_job(task.job_id)
        with closing(TestStorage(self.path)) as standby:
            self.assertIsNone(standby.claim_job(task.job_id))
            self.assertEqual(standby.recover_jobs(), [])
            standby.recover_jobs(now=active.lease_until)
            replacement = standby.claim_job(task.job_id)
            self.assertNotEqual(replacement.owner_id, active.owner_id)
            self.assertEqual(replacement.attempts, active.attempts + 1)
            with self.assertRaises(JobStopped):
                owner.checkpoint_job(active, owner.load("room"))
            self.assertFalse(owner.finish_job(active, "succeeded"))
            self.assertTrue(standby.finish_job(replacement, "succeeded"))
            self.assertEqual(owner.get_job(task.root_job_id).status, "succeeded")

    def prepare_replies(self, *, question=False):
        db = self.store
        session = AgentScopeSessionManager(
            db, lambda *_: self.fail("调度检查不应调用模型"), entry_name="Leader",
            retryable=lambda _: True, wait_for_members=True,
        )
        leader = db.claim_job(db.enqueue_message("room", "check", None, "react").job_id)
        for name in ("A", "B"):
            db.send_mail(leader, member_key("room", name), "Leader", "check", "assign:" + name)
        db.finish_job(leader, "succeeded")
        a, b = [db.claim_job(job.job_id) for job in db.pending_jobs()]
        for sender in (a, b):
            report = MemberReport.ask("Which site?") if sender == a and question else None
            db.send_mail(sender, "room", sender.member_name, sender.member_name, report_key(sender),
                         final_delivery=True, report=report)
        db.finish_job(a, "succeeded")
        first, second = db.pending_jobs()
        return session.runtime._eligible, first, second, b

    def test_react_merges_ready_replies_once_with_a_bounded_wait(self):
        eligible, first, second, worker = self.prepare_replies()
        db = self.store
        for _ in range(2):
            self.assertFalse(eligible(first))
            self.assertFalse(eligible(second))
        cutoff = first.payload["reported_at"] + MAX_REPLY_WAIT_SECONDS
        batch = ReplyBatch.for_react(first, db.children(first), now=cutoff)
        self.assertEqual(batch.sequences, (first.inbox_seq,))
        db.finish_job(worker, "succeeded")
        self.assertTrue(eligible(first))
        leader = db.claim_job(first.job_id)
        letters = db.unread_mail(leader)
        self.assertEqual([item.hint for _, item in letters], ["A", "B"])
        db.bind_input(leader, db.load("room"), [seq for seq, _ in letters])
        self.assertEqual(db.get_job(second.job_id).status, "succeeded")
        self.assertEqual(db.pending_jobs(), [])
        events = db.history.events(leader.root_job_id, 0, 100)
        self.assertEqual(sum(e.kind == "mail_wait" for e in events), 1)
        received, = [e for e in events if e.kind == "mail_received"]
        self.assertEqual(received.attributes["count"], 2)
        self.assertEqual(received.links, ["job:" + r.payload["source_job_id"] for r in (first, second)])
        db.finish_job(leader, "succeeded")
        self.assertEqual(db.get_job(leader.root_job_id).status, "succeeded")

    def test_question_bypasses_aggregation_without_acknowledging_unready_mail(self):
        eligible, first, second, worker = self.prepare_replies(question=True)
        db = self.store
        self.assertTrue(eligible(first))
        self.assertFalse(eligible(second))
        leader = db.claim_job(first.job_id)
        self.assertEqual([seq for seq, _ in db.unread_mail(leader)], [first.inbox_seq])
        with self.assertRaises(JobConflict):
            db.bind_input(leader, db.load("room"), [first.inbox_seq, second.inbox_seq])
        db.bind_input(leader, db.load("room"), [first.inbox_seq])
        self.assertFalse(db.get_job(second.job_id).input_bound)
        db.finish_job(leader, "succeeded")
        db.finish_job(worker, "succeeded")
        self.assertTrue(eligible(second))

    def test_refresh_depends_on_mail_order_instead_of_assignment_order(self):
        db = self.store
        for query_first in (True, False):
            with self.subTest(query_first=query_first):
                room = str(query_first)
                leader = db.claim_job(db.enqueue_message(room, "update and verify", None).job_id)
                order = ("Writer", "Reader") if query_first else ("Reader", "Writer")
                for name in order:
                    options = ({"target": {"quantity": 3}} if name == "Writer"
                               else {"query_key": DelegationPolicy.query_key("stock")})
                    db.send_mail(leader, member_key(room, name), "Leader", name, "assign:" + name, **options)
                db.finish_job(leader, "succeeded")
                first, last = [db.claim_job(job.job_id) for job in db.pending_jobs()]
                for worker in (last, first):
                    report = (MemberReport.deliver("value") if worker.member_name == "Reader" else
                              MemberReport.from_outcome(ExecutionOutcome(state="succeeded")))
                    db.send_mail(worker, room, worker.member_name, report.content, report_key(worker),
                                 final_delivery=True, report=report)
                    db.finish_job(worker, "succeeded")
                reply = db.claim_job(db.pending_jobs()[0].job_id)
                db.bind_input(reply, db.load(room), [seq for seq, _ in db.unread_mail(reply)])
                policy = DelegationPolicy(ExecutionContext.from_jobs(reply, db.children(reply)))
                self.assertEqual(policy.allows("Reader", None, "stock"), query_first)
                self.assertFalse(policy.allows("Writer", {"quantity": 3}, "update"))
                db.finish_job(reply, "succeeded")


class DeliveryRecoveryTests(IsolatedAsyncioTestCase):
    async def test_bad_attachments_can_only_fall_back_to_verified_receipts(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(closing(TestStorage(folder / "receipts")))
        ref = "res_" + "a" * 32
        for room, ids in (("duplicate", [ref, ref]), ("missing", [ref]), ("no-receipt", [ref])):
            with self.subTest(room=room):
                leader = db.claim_job(db.enqueue_message(room, "update", None).job_id)
                db.send_mail(leader, member_key(room, "Writer"), "Leader", "update", "assign:Writer")
                db.finish_job(leader, "succeeded")
                worker = db.claim_job(db.pending_jobs()[0].job_id)
                if room != "no-receipt":
                    call = tool_call("update", quantity=3)
                    call.state = ToolCallState.ASKING
                    state = db.load(worker.actor_session_key)
                    state.reply_id = "reply"
                    state.context.append(AssistantMsg("Writer", [call], id=state.reply_id))
                    tag_reply(state, worker)
                    db.bind_input(worker, state, [worker.inbox_seq])
                    db.finish_job(worker, "waiting_approval", state)
                    db.enqueue_decision(room, state.reply_id, True, None, tool_call_id=call.id)
                    worker = db.claim_job(worker.job_id)
                    self.assertTrue(db.begin_external(worker))
                    state.get_reply_message().content[0].state = ToolCallState.FINISHED
                    state.append_context("Writer", [ToolResultBlock(
                        id=call.id, name=call.name, output="OK", state=ToolResultState.SUCCESS,
                    )])
                    db.checkpoint_job(worker, state)
                box = MemberMailbox(db, AsyncMock(), worker, "Leader", "Writer", approval_tools=frozenset({"update"}))
                text = json.dumps({"content": "unverified text", "attachments": ids})
                if room == "no-receipt":
                    with self.assertRaises(ArtifactError):
                        await box.report_to_requester(text)
                    self.assertFalse(db.has_delivery(worker, report_key(worker)))
                    continue
                await box.report_to_requester(text)
                db.finish_job(worker, "succeeded")
                delivery, = db.pending_jobs()
                self.assertEqual(delivery.payload["report"]["outcome"]["state"], "succeeded")
                self.assertNotIn("attachments", delivery.payload)
                self.assertNotIn("unverified text", delivery.payload["report"]["content"])
                db.finish_job(db.claim_job(delivery.job_id), "succeeded")

    async def test_crash_after_answer_checkpoint_only_redelivers_the_answer(self):
        class ProcessLost(BaseException):
            """模拟进程退出，跳过运行时对普通异常的结算。"""

        folder = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(closing(TestStorage(folder / "mailbox")))
        prompt = folder / "reader.md"
        prompt.write_text("---\ndescription: Read documents\n---\nCheck the document.", encoding="utf8")
        member = MemberRegistration(AgentRole("reader", "Reader", prompt), lambda *_: ())
        respond = Mock(return_value=text_response("final document status"))
        service = create_team_service(db, ScriptedModel(respond), members=(member,))
        self.addAsyncCleanup(service.shutdown)
        leader = db.claim_job(db.enqueue_message("room", "review", None).job_id)
        db.send_mail(leader, member_key("room", "Reader"), "Leader", "read document", "assign:reader")
        db.finish_job(leader, "succeeded")
        task, = db.pending_jobs()
        with patch.object(MemberMailbox, "report_to_requester", side_effect=ProcessLost):
            with self.assertRaises(ProcessLost):
                await service.runtime.run(db.claim_job(task.job_id, retryable=False))
        self.assertFalse(db.has_delivery(task, report_key(task)))
        db.release_claims()
        db.recover_jobs()
        await service.runtime.run(db.claim_job(task.job_id, retryable=False))
        self.assertEqual(db.get_job(task.job_id).status, "succeeded")
        respond.assert_called_once()
        delivery, = db.pending_jobs()
        self.assertEqual(delivery.payload["report"]["content"], "final document status")
        self.assertEqual(delivery.payload["source_job_id"], task.job_id)
