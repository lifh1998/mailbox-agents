"""让两个专家在投信和结算之间交错，直接检查读信及绑定事务。"""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.domain.coordination import ExecutionContext
from core.domain.identity import MemberIdentity, member_key
from core.domain.jobs import JobConflict
from core.runtime.assembly import AgentScopeSessionManager
from tests.support.postgres import TestStorage


class MailReadinessTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(TestStorage(Path(temp) / "team.db")))
        session = AgentScopeSessionManager(
            self.store, lambda *_: self.fail("不应调用模型"), entry_name="Leader",
            retryable=lambda _: True, wait_for_members=True,
        )
        self.eligible = session.runtime._eligible

    def prepare(self, *, legacy=False, mode="react"):
        store = self.store
        request = store.enqueue_message("chat", "check", None, mode)
        leader = store.claim_job(request.job_id)
        for name in ("A", "B"):
            store.send_mail(leader, member_key("chat", name), "Leader", "check", "assign:" + name)
        store.finish_job(leader, "succeeded")
        a, b = [store.claim_job(item.job_id) for item in store.pending_jobs()]
        for worker in (a, b):
            name = worker.member_name
            store.send_mail(worker, "chat", name, name, "report:" + name, final_delivery=True)
        store.finish_job(a, "succeeded")
        first, second = store.pending_jobs()
        if legacy:
            with store.transaction():
                store._db.execute("UPDATE jobs SET input_json = '{}' WHERE job_id = %s", (second.job_id,))
                store._db.execute("UPDATE inbox SET source_job_id = NULL WHERE seq = %s", (second.inbox_seq,))
            second = store.get_job(second.job_id)
        return first, second, b

    def receive(self, job):
        with self.store.transaction():
            mail = self.store.unread_mail(job)
            self.store.bind_input(job, self.store.load("chat"), [seq for seq, _ in mail])
        return [letter.hint for _, letter in mail]

    def test_before_worker_finishes_only_ready_mail_is_read_and_acknowledged(self):
        first, second, worker = self.prepare()
        self.assertTrue(self.eligible(first))
        self.assertFalse(self.eligible(second))
        leader = self.store.claim_job(first.job_id)
        self.assertEqual(self.receive(leader), ["A"])
        self.assertFalse(self.store.get_job(second.job_id).input_bound)
        self.assertEqual(self.store.pending_jobs(), [second])
        self.store.finish_job(leader, "succeeded")
        self.store.finish_job(worker, "succeeded")
        self.assertTrue(self.eligible(second))
        last = self.store.claim_job(second.job_id)
        self.assertEqual(self.receive(last), ["B"])
        self.assertEqual(self.store.unread_mail(last), [])
        self.store.finish_job(last, "succeeded")
        self.assertEqual(self.store.get_job(last.root_job_id).status, "succeeded")

    def test_legacy_reply_waits_for_all_members_and_failure_is_preserved(self):
        first, second, worker = self.prepare(legacy=True)
        leader = self.store.claim_job(first.job_id)
        self.assertFalse(self.eligible(second))
        self.assertEqual(self.receive(leader), ["A"])
        self.store.finish_job(worker, "failed", detail="after report")
        self.assertTrue(self.eligible(second))
        self.assertEqual(self.receive(leader), ["B"])
        self.store.finish_job(leader, "succeeded")
        self.assertEqual(self.store.get_job(leader.root_job_id).status, "failed")

    def test_rename_during_handoff_keeps_source_and_pending_work_distinct(self):
        a = MemberIdentity("a", "A", "A")
        self.store.bind_roles((a, MemberIdentity("b", "B", "B")))
        first, second, worker = self.prepare()
        self.store.bind_roles((a, MemberIdentity("b", "Reviewer", "B")))
        leader = self.store.claim_job(first.job_id)
        self.assertEqual(self.receive(leader), ["A"])
        progress = ExecutionContext.from_jobs(leader, self.store.children(leader))
        self.assertEqual([(item.member, item.status) for item in progress.assignments],
                         [("A", "result"), ("Reviewer", "pending")])
        self.assertFalse(self.store.get_job(second.job_id).input_bound)
        self.store.finish_job(worker, "succeeded")
        self.assertEqual(self.receive(leader), ["B"])
        progress = ExecutionContext.from_jobs(leader, self.store.children(leader))
        self.assertEqual(progress.assignments[1].member, "Reviewer")
        self.assertEqual(progress.assignments[1].status, "result")

    def test_cannot_force_acknowledgement_of_unready_mail(self):
        first, second, _ = self.prepare()
        leader = self.store.claim_job(first.job_id)
        with self.assertRaises(JobConflict):
            self.store.bind_input(leader, self.store.load("chat"), [first.inbox_seq, second.inbox_seq])
        self.assertFalse(self.store.get_job(first.job_id).input_bound)
        self.assertFalse(self.store.get_job(second.job_id).input_bound)

    def test_merge_both_when_ready_including_failed_source(self):
        first, second, worker = self.prepare()
        self.store.finish_job(worker, "failed", detail="after report")
        leader = self.store.claim_job(first.job_id)
        self.assertEqual(self.receive(leader), ["A", "B"])
        self.assertEqual(self.store.get_job(second.job_id).status, "succeeded")
        self.store.finish_job(leader, "succeeded")
        self.assertEqual(self.store.get_job(leader.root_job_id).status, "failed")

    def test_source_must_belong_to_the_same_root(self):
        first, _, _ = self.prepare()
        family = self.store.children(first)
        self.assertTrue(first.reply_ready(family))
        self.assertFalse(replace(first, root_job_id="different").reply_ready(family))

    def test_plan_never_merges_replies(self):
        first, second, worker = self.prepare(mode="plan")
        self.store.finish_job(worker, "succeeded")
        leader = self.store.claim_job(first.job_id)
        self.assertEqual(self.receive(leader), ["A"])
        self.assertFalse(self.store.get_job(second.job_id).input_bound)
