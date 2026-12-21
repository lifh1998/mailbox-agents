"""跨会话授权、提取顺序和 PostgreSQL 多连接领取。所有数据均在独立临时库。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import time
from unittest import TestCase
from unittest.mock import patch

from agentscope.message import ToolCallBlock, ToolCallState
from agentscope.state import AgentState

from core.domain.identity import MemberIdentity, conversation_key, member_key
from core.domain.jobs import JobStopped
from core.domain.memory import MemoryDraft, MemoryValidationError
from tests.support.postgres import TestStorage


def draft(key="layout", content="简短回答", role_id=""):
    return MemoryDraft(role_id, key, content, "preference", .8, None)


class MemoryStorageTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.path = Path(temp) / "team.db"
        self.store = self.open_store()
        self.memories = self.store.memories

    def open_store(self):
        return self.enterContext(closing(TestStorage(self.path)))

    def start(self, room="main", user="alice"):
        request = self.store.enqueue_message(conversation_key(user, room), "review", None)
        return self.store.claim_job(request.job_id)

    def finish(self, room="main", user="alice"):
        job = self.start(room, user)
        self.store.finish_job(job, "succeeded")
        return job

    def delegate(self, leader):
        self.store.bind_roles((MemberIdentity("review", "Editor", "Editor"),))
        self.store.send_mail(leader, member_key(leader.conversation_id, "Editor"), "Leader", "check", "assign")
        self.store.finish_job(leader, "succeeded")
        member, = self.store.pending_jobs()
        return self.store.claim_job(member.job_id)

    def test_cross_session_scope_and_renamed_expert(self):
        leader = self.start()
        shared = self.memories.put(leader, draft())
        private = self.memories.put(leader, draft(role_id="leader"))
        worker = self.delegate(leader)
        with self.assertRaises(MemoryValidationError):
            self.memories.put(worker, draft("other"))
        with self.assertRaises(MemoryValidationError):
            self.memories.forget(worker, shared.memory_id)
        item = self.memories.put(worker, draft(role_id="review"))
        self.assertIsNone(self.memories.find("alice", "review", private.memory_id))
        self.assertEqual(self.memories.find("alice", "review", shared.memory_id), shared)
        other = self.start("second")
        with self.assertRaises(MemoryValidationError):
            self.memories.forget(other, item.memory_id)
        self.assertEqual(self.memories.candidates("bob", "review"), [])
        self.assertIsNone(self.memories.find("alice", "leader", item.memory_id))
        self.assertEqual(self.memories.current("alice", "leader", item.key), private)
        self.assertIsNone(self.memories.current("alice", "unrelated", item.key))
        self.assertEqual(self.memories.candidates("alice", "unrelated"), [shared])
        reopened = self.open_store()
        reopened.bind_roles((MemberIdentity("review", "Publisher", "Editor"),))
        self.assertEqual(reopened.get_job(worker.job_id).identity.role_id, item.role_id)
        self.assertEqual(reopened.memories.current("alice", "review", "layout"), item)

    def test_stale_and_forged_job_cannot_change_another_users_data(self):
        job = self.start()
        spoofed = replace(job, conversation_id=conversation_key("bob", "main"))
        self.assertEqual(self.memories.put(spoofed, draft()).user_id, "alice")
        self.store.recover_jobs(now=job.lease_until)
        with self.assertRaises(JobStopped):
            self.memories.put(job, draft(content="obsolete"))
        self.assertFalse(self.memories.candidates("bob", "leader"))

    def test_deduplication_expiration_and_conflict(self):
        job = self.start()
        first = self.memories.put(job, draft("ＬＡＹＯＵＴ", "Use  Notes"))
        self.assertEqual(self.memories.put(job, draft("layout", "USE Notes")), first)
        self.assertEqual(self.memories.put(job, draft("other", "use notes")), first)
        changed = self.memories.put(job, draft("layout", "换行展示"))
        self.assertEqual(changed.memory_id, first.memory_id)
        self.assertEqual(changed.version, 2)
        temporary = self.memories.put(job, replace(draft("other", "明天出差"), expires_at=time() + 60))
        with self.assertRaises(MemoryValidationError):
            self.memories.put(job, draft("layout", "明天出差"))
        self.assertEqual(self.memories.current("alice", "", "layout"), changed)
        with patch("core.adapters.postgres.memory.time", return_value=temporary.expires_at):
            self.assertEqual(self.memories.candidates("alice", "leader"), [changed])
            self.assertIsNone(self.memories.find("alice", "leader", temporary.memory_id))
            self.assertIsNone(self.memories.current("alice", "", "other"))

    def test_only_fresh_successes_queue_and_registration_is_atomic(self):
        self.finish()
        self.memories.configure_extraction(True)
        for status in ("failed", "cancelled", "interrupted"):
            self.store.finish_job(self.start(), status)
        job = self.start()
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.store.transaction():
                self.store.finish_job(job, "succeeded")
                raise RuntimeError("rollback")
        self.assertIsNone(self.memories.claim())
        self.store.finish_job(job, "succeeded")
        self.assertTrue(self.memories.complete(self.memories.claim(), [draft()]))
        self.assertIsNone(self.memories.claim())

    def test_queue_registration_fault_does_not_reverse_front_task(self):
        self.memories.configure_extraction(True)
        self.store._db.execute("""
            CREATE FUNCTION refuse_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'private storage message';
            END $$;
            CREATE TRIGGER refuse_enqueue BEFORE INSERT ON memory_extractions
            FOR EACH ROW EXECUTE FUNCTION refuse_enqueue()
        """)
        with self.assertLogs("core.adapters.postgres.memory_queue", "WARNING") as logs:
            request = self.finish()
        self.assertNotIn("private storage message", str(logs.output))
        self.assertEqual(self.store.get_job(request.root_job_id).status, "succeeded")
        self.assertIsNone(self.memories.claim())

    def test_rejected_management_does_not_enqueue(self):
        self.memories.configure_extraction(True)
        job = self.start()
        state = AgentState(session_id=job.conversation_id, reply_id="approval")
        state.append_context("Leader", [ToolCallBlock(
            id="ask", name="remember", input="{}", state=ToolCallState.ASKING,
        )])
        self.store.finish_job(job, "waiting_approval", state)
        self.assertIsNone(self.memories.claim())
        choice = self.store.enqueue_decision(job.conversation_id, "approval", False, None)
        self.store.finish_job(self.store.claim_job(choice.job_id), "succeeded")
        self.assertIsNone(self.memories.claim())

    def test_late_extraction_cannot_overwrite_newer_or_explicit_value(self):
        self.memories.configure_extraction(True)
        self.finish("early")
        self.finish("late")
        first, second = self.memories.claim(), self.memories.claim()
        self.memories.complete(second, [draft(content="新偏好")])
        self.memories.complete(first, [draft(content="旧偏好")])
        self.assertEqual(self.memories.current("alice", "", "layout").content, "新偏好")
        with self.assertRaisesRegex(MemoryValidationError, "原主题"):
            self.memories.put(self.start("extra"), draft("other", "新偏好"))
        manual = self.memories.put(self.start(), draft(content="新偏好"))
        self.assertTrue(manual.explicit)
        self.finish("later")
        self.memories.complete(self.memories.claim(), [draft(content="覆盖")])
        self.assertEqual(self.memories.current("alice", "", "layout"), manual)

    def test_forget_masks_in_flight_work_and_same_topic_or_content_only_for_owner(self):
        self.memories.configure_extraction(True)
        self.finish("old")
        pending = self.memories.claim()
        other = self.finish("old", user="bob")
        job = self.start()
        note = self.memories.put(job, draft(content="Use Notes"))
        self.memories.forget(job, note.memory_id)
        self.assertTrue(self.memories.complete(pending, [draft("rewritten", "文字被改写")]))
        self.assertTrue(self.memories.complete(self.memories.claim(), [draft()]))
        self.assertEqual(self.memories.current("bob", "", "layout").source_root_id, other.root_job_id)
        self.finish("new")
        self.memories.complete(self.memories.claim(), [
            draft(content="不同内容"), draft("other", "ＵＳＥ notes"), draft("valid", "另一个约定"),
        ])
        self.assertEqual([i.key for i in self.memories.candidates("alice", "leader")], ["valid"])
        restored = self.memories.put(self.start("again"), draft(content="Use Notes"))
        self.assertNotEqual(restored.memory_id, note.memory_id)
        self.assertIsNone(self.memories.find("alice", "leader", note.memory_id))

    def test_expert_extraction_must_have_an_acknowledged_report(self):
        self.memories.configure_extraction(True)
        member = self.delegate(self.start())
        self.store.send_mail(member, member.conversation_id, "Editor", "ok", "report:review", final_delivery=True)
        self.store.finish_job(member, "succeeded")
        reply, = self.store.pending_jobs()
        leader = self.store.claim_job(reply.job_id)
        self.store.bind_input(leader, self.store.load(leader.conversation_id), [reply.inbox_seq])
        self.store.finish_job(leader, "succeeded")
        ticket = self.memories.claim()
        with self.assertRaises(MemoryValidationError):
            self.memories.complete(ticket, [draft(), draft(role_id="other")])
        self.assertEqual(self.memories.candidates("alice", "leader"), [])
        self.assertTrue(self.memories.complete(ticket, [draft(role_id="review")]))
        self.assertIsNotNone(self.memories.current("alice", "review", "layout"))

    def test_two_workers_and_lease_fencing(self):
        self.memories.configure_extraction(True)
        self.finish()
        barrier = Barrier(2, timeout=10)

        def compete(_):
            with closing(TestStorage(self.path)) as store:
                store.memories.configure_extraction(True)
                barrier.wait()
                return store.memories.claim()

        with ThreadPoolExecutor(max_workers=2) as pool:
            old, = [ticket for ticket in pool.map(compete, (1, 2)) if ticket]
        with patch("core.adapters.postgres.memory_queue.time", return_value=time() + 121):
            current = self.memories.claim()
            self.assertEqual(current.attempts, 2)
            self.assertFalse(self.memories.complete(old, [draft()]))
            self.memories.release(old)
            self.assertTrue(self.memories.complete(current, [draft()]))
            self.assertFalse(self.memories.complete(current, [draft()]))

    def test_reopened_queue_waits_for_enable_and_crash_budget_is_finite(self):
        self.memories.configure_extraction(True)
        self.finish()
        reopened = self.open_store().memories
        self.assertIsNone(reopened.claim())
        reopened.configure_extraction(True)
        now = time()
        for attempt in range(1, 4):
            with patch("core.adapters.postgres.memory_queue.time", return_value=now):
                self.assertEqual(reopened.claim().attempts, attempt)
            now += 121
        with patch("core.adapters.postgres.memory_queue.time", return_value=now):
            self.assertIsNone(reopened.claim())
        row = self.store._db.execute("SELECT status, failure FROM memory_extractions").fetchone()
        self.assertEqual((row["status"], row["failure"]), ("failed", "lease_expired"))

    def test_release_retry_backoff_and_failure_redaction(self):
        self.memories.configure_extraction(True)
        self.finish()
        self.memories.release(self.memories.claim())
        clock = time()
        for attempt in range(1, 4):
            with patch("core.adapters.postgres.memory_queue.time", return_value=clock):
                ticket = self.memories.claim()
                self.assertEqual(ticket.attempts, attempt)
                self.memories.fail(ticket, "do not log this")
                self.assertIsNone(self.memories.claim())
                clock += 10
        with patch("core.adapters.postgres.memory_queue.time", return_value=clock):
            self.assertIsNone(self.memories.claim())
        row = self.store._db.execute("SELECT status, failure FROM memory_extractions").fetchone()
        self.assertEqual((row["status"], row["failure"]), ("failed", "error"))
