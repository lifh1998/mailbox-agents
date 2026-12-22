"""让两个专家在投信和结算之间交错，直接检查读信及绑定事务。"""

import asyncio
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from agentscope.message import HintBlock

from core.agents.mailbox import ASK_TOOL
from core.domain.coordination import ExecutionContext
from core.domain.identity import MemberIdentity, member_key
from core.domain.jobs import JobConflict
from core.domain.mailbox import MAX_REPLY_WAIT_SECONDS, ReplyBatch
from core.domain.outcomes import MemberReport
from core.runtime.assembly import AgentScopeSessionManager
from core.team import AgentRole, MemberRegistration, TeamApp
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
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

    def prepare(self, *, legacy=False, mode="react", question=False):
        store = self.store
        request = store.enqueue_message("chat", "check", None, mode)
        leader = store.claim_job(request.job_id)
        for name in ("A", "B"):
            store.send_mail(leader, member_key("chat", name), "Leader", "check", "assign:" + name)
        store.finish_job(leader, "succeeded")
        a, b = [store.claim_job(item.job_id) for item in store.pending_jobs()]
        for worker in (a, b):
            name = worker.member_name
            report = MemberReport.ask("请补充范围") if worker == a and question else None
            store.send_mail(worker, "chat", name, name, "report:" + name, final_delivery=True, report=report)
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

    def test_ordinary_queries_wait_for_settlement_and_merge_once(self):
        first, second, worker = self.prepare()
        for _ in range(3):
            self.assertFalse(self.eligible(first))
            self.assertFalse(self.eligible(second))
        waits = [event for event in self.store.history.events(first.root_job_id, 0, 100)
                 if event.kind == "mail_wait"]
        self.assertEqual([event.job_id for event in waits], [first.job_id])
        self.assertEqual(self.store.unread_mail(first), [])
        self.store.finish_job(worker, "succeeded")
        self.assertTrue(self.eligible(first))
        leader = self.store.claim_job(first.job_id)
        self.assertEqual(self.receive(leader), ["A", "B"])
        events = self.store.history.events(first.root_job_id, 0, 100)
        received, = [e for e in events if e.kind == "mail_received" and e.job_id == first.job_id]
        self.assertEqual(received.attributes["count"], 2)
        self.assertEqual(received.links, ["job:" + r.payload["source_job_id"] for r in (first, second)])
        self.assertEqual(self.store.get_job(second.job_id).status, "succeeded")
        self.assertFalse(self.store.pending_jobs())
        self.store.finish_job(leader, "succeeded")
        self.assertEqual(self.store.get_job(first.root_job_id).status, "succeeded")

    def test_slow_sibling_does_not_block_forever_or_reset_deadline_on_recovery(self):
        first, _, worker = self.prepare()
        cutoff = first.payload["reported_at"] + MAX_REPLY_WAIT_SECONDS
        family = self.store.children(first)
        self.assertTrue(ReplyBatch.for_react(first, family, now=cutoff - 1).waiting)
        self.assertEqual(ReplyBatch.for_react(first, family, now=cutoff).sequences, (first.inbox_seq,))
        self.assertEqual(self.store.get_job(worker.job_id).status, "running")

    def test_active_leader_does_not_bind_early_and_recovery_keeps_both_receipts(self):
        store = self.store
        request = store.enqueue_message("chat", "check", None, "react")
        leader = store.claim_job(request.job_id)
        for name in ("A", "B"):
            store.send_mail(leader, member_key("chat", name), "Leader", "check", "assign:" + name)
        first, second = store.pending_jobs()
        a = store.claim_job(first.job_id)
        store.send_mail(a, "chat", "A", "A", "report:A", final_delivery=True)
        store.finish_job(a, "succeeded")
        # 一封已就绪，另一份分工仍在排队。模拟同一次 Leader 执行里的下一次推理。
        self.assertEqual(self.receive(leader), [])
        b = store.claim_job(second.job_id)
        self.assertEqual(self.receive(leader), [])
        store.send_mail(b, "chat", "B", "B", "report:B", final_delivery=True)
        store.finish_job(b, "succeeded")
        self.assertEqual(self.receive(leader), ["A", "B"])
        store.release_claims()
        store.recover_jobs()
        retry = store.claim_job(leader.job_id)
        self.assertTrue(retry.input_bound)
        self.assertEqual(store.unread_mail(retry), [])
        self.assertEqual([item.hint for item in store.received_mail(retry)], ["A", "B"])

    def test_priority_reports_and_breakpoints_do_not_wait_for_other_queries(self):
        first, _, worker = self.prepare()
        family = self.store.children(first)
        source = next(job for job in family if job.job_id == first.payload["source_job_id"])

        def check_immediate(changed):
            siblings = [changed if item.job_id == changed.job_id else item for item in family]
            self.assertEqual(ReplyBatch.for_react(first, siblings).sequences, (first.inbox_seq,))

        for kind in ("need_information", "blocked", "failed", "rejected"):
            check_immediate(replace(first, input_json=json.dumps({**first.payload, "report_kind": kind})))
        for status in ("waiting_approval", "waiting_user_input"):
            check_immediate(replace(worker, status=status))
        for status in ("interrupted", "failed", "cancelled"):
            check_immediate(replace(source, status=status))
        for task in ({"target": {"id": 1}}, {"targets": [{"id": 1}]}, {"review_required": True}):
            check_immediate(replace(source, input_json=json.dumps(task)))

    def test_before_worker_finishes_only_ready_mail_is_read_and_acknowledged(self):
        first, second, worker = self.prepare(question=True)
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
        self.assertTrue(self.eligible(first))
        self.assertFalse(self.eligible(second))
        self.store.finish_job(worker, "succeeded")
        leader = self.store.claim_job(first.job_id)
        self.assertEqual(self.receive(leader), ["A"])
        self.assertFalse(self.store.get_job(second.job_id).input_bound)


class LiveMailboxTests(IsolatedAsyncioTestCase):
    async def test_parallel_queries_trigger_one_synthesis_and_order_tool_events(self):
        release = asyncio.Event()
        syntheses = []
        names = ("Alpha", "Beta")

        def leader(messages, tools):
            letters = [b.source for m in messages for b in m.content
                       if isinstance(b, HintBlock) and b.source in names]
            if not letters:
                return call_tools(*(tool_call(ASK_TOOL, to=n, brief=f"Read {n}") for n in names))
            syntheses.append(letters)
            return text_response("Received both")

        class SlowReader(ScriptedModel):
            async def __call__(self, *args, **kwargs):
                await release.wait()
                return await super().__call__(*args, **kwargs)

        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "jobs")) as store:
            prompt = Path(tmp) / "reader.md"
            prompt.write_text("---\ndescription: Read data.\n---\nRead the assignment.", encoding="utf8")
            members = tuple(
                MemberRegistration(
                    AgentRole(name.lower(), name, prompt), lambda *_: (),
                    model=model(lambda *_, who=name: text_response(who)),
                )
                for name, model in zip(names, (ScriptedModel, SlowReader))
            )
            async with TeamApp(members=members).open(store, ScriptedModel(leader)) as team, asyncio.timeout(20):
                request = await team.sessions.submit("trace", "Read both", mode="react")
                while not any(e.kind == "mail_wait" for e in store.history.events(request.root_job_id, 0, 100)):
                    await asyncio.sleep(.02)
                self.assertEqual(syntheses, [])
                release.set()
                while (view := team.sessions.get("trace")).busy:
                    await asyncio.sleep(.02)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
                self.assertEqual(syntheses, [list(names)])
                events = store.history.events(request.root_job_id, 0, 200)
                self.assertCountEqual([e.actor for e in events if e.kind == "report"], names)
                self.assertFalse(any(e.kind == "tool_call" and e.actor in names for e in events))
                calls = [e for e in events if e.kind == "tool_call" and e.name == ASK_TOOL]
                self.assertEqual(len(calls), 2)
                for call in calls:
                    spans = [e for e in events if e.span_id == call.span_id]
                    self.assertEqual([e.kind for e in spans], ["tool_call", "tool_start", "tool_result"])
                    self.assertGreaterEqual(spans[-1].duration_ms, 0)
