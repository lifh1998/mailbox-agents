"""使用真实持久化连接验证协助转交、恢复及临时文件权限。"""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import ToolCallBlock, ToolCallState
from agentscope.state import AgentState

from core.agents.state import read_pause, tag_reply
from core.domain.artifacts import ArtifactError, ArtifactScope
from core.domain.assistance import ASSIST_TOOL, AssistanceRequest, AssistanceResult, CommunicationPolicy
from core.domain.identity import MemberIdentity, conversation_key, member_key
from core.domain.jobs import JobConflict
from core.domain.plan import Plan, StepSpec
from tests.support.postgres import TestStorage


class AssistanceStorageTests(IsolatedAsyncioTestCase):
    roles = tuple(MemberIdentity(name.lower(), name, name) for name in ("A", "B", "C"))
    policy = CommunicationPolicy(mode="controlled", routes={"a": ["b"], "b": ["a"], "c": ["b"]})
    result = AssistanceResult(status="completed", content="confirmed")

    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory()))
        self.path = path / "assist.db"
        self.room = conversation_key("alice", "one")
        self.db = self.connect()

    def connect(self):
        store = self.enterContext(closing(TestStorage(self.path)))
        store.bind_roles(self.roles)
        return store

    def assign(self, *members, mode="react"):
        first = self.db.enqueue_message(self.room, "inspect", None, mode)
        leader = self.db.claim_job(first.job_id)
        if mode == "plan":
            plan = Plan.create([
                StepSpec(id="a", title="A", agent="A", instruction="read"),
                StepSpec(id="b", title="B", agent="B", instruction="verify", depends_on=["a"]),
            ], {"A", "B"})
            plan.advance()
            self.db.save_execution_plan(leader, plan, "Leader")
        for index, name in enumerate(members):
            self.db.send_mail(leader, member_key(self.room, name), "Leader", "inspect", f"assign:{index}",
                              step_id=name.lower() if mode == "plan" else None)
        self.db.finish_job(leader, "succeeded")
        return [self.db.claim_job(item.job_id) for item in self.db.pending_jobs()]

    def park(self, job, agent="b", objective="inspect", *, call="c", policy=None, attachments=()):
        request = AssistanceRequest(agent=agent, objective=objective, attachments=list(attachments))
        state = AgentState(session_id=job.actor_session_key, reply_id="reply")
        state.append_context(job.member_name, [ToolCallBlock(
            name=ASSIST_TOOL, input=request.model_dump_json(), id=call, state=ToolCallState.SUBMITTED,
        )])
        tag_reply(state, job)
        return self.db.park_assistance(job, state, read_pause(state, "assistance"), request, policy or self.policy)

    def helper(self):
        job, = [item for item in self.db.pending_jobs() if item.is_assistance]
        return job

    def test_resume_keeps_assignment_and_reuses_result_without_repeating_a_query(self):
        first, next_assignment = self.assign("A", "A")
        self.assertIsNone(next_assignment)
        self.assertTrue(self.park(first))
        self.assertFalse(self.park(first))
        self.assertEqual(self.db.get_job(first.job_id).status, "waiting_assistance")
        self.assertEqual(self.db.active_root(self.room).job_id, first.root_job_id)
        self.assertIsNone(self.db.claim_job(self.db.pending_jobs()[0].job_id))
        self.assertTrue(self.db.load(first.actor_session_key).has_awaiting_tool_calls())
        helper = self.db.claim_job(self.helper().job_id)
        self.assertNotEqual(helper.actor_session_key, member_key(self.room, "B"))
        self.assertEqual(helper.identity.role_id, "b")
        self.assertTrue(self.db.finish_assistance(helper, self.result))
        self.assertFalse(self.db.finish_assistance(helper, self.result))
        resumed = self.db.claim_job(first.job_id)
        self.assertNotEqual(resumed.turn_id, first.turn_id)
        self.assertEqual(resumed.inbox_seq, first.inbox_seq)
        pause, result = self.db.assistance_result(resumed)
        self.assertEqual((pause.tool_call_id, result), ("c", self.result))
        self.park(resumed, objective=" inspect ", call="c2")
        again = self.db.claim_job(first.job_id)
        self.assertEqual(self.db.assistance_result(again)[0].tool_call_id, "c2")
        self.assertEqual(len([j for j in self.db.children(again) if j.is_assistance]), 1)
        self.assertEqual(self.db.interactions.for_job(first.job_id), [])

    def test_claim_takeover_rename_and_atomic_delivery(self):
        requester, = self.assign("A")
        self.park(requester)
        stale = self.db.claim_job(self.helper().job_id)
        other = self.connect()
        other.bind_roles((self.roles[0], MemberIdentity("b", "Renamed", "B")))
        other.recover_jobs(now=stale.lease_until + .5)
        fresh = other.claim_job(stale.job_id)
        self.assertEqual(fresh.member_name, "Renamed")
        self.assertFalse(self.db.finish_assistance(stale, self.result))
        with self.assertRaisesRegex(RuntimeError, "rollback"), other.transaction():
            other.finish_assistance(fresh, self.result)
            raise RuntimeError("rollback")
        self.assertEqual(other.get_job(requester.job_id).status, "waiting_assistance")
        self.assertEqual(other.get_job(stale.job_id).status, "running")
        other.finish_assistance(fresh, self.result)
        resumed = self.db.claim_job(requester.job_id)
        self.assertEqual(self.db.assistance_result(resumed)[1], self.result)
        with self.assertRaises(JobConflict):
            self.db.assistance_result(replace(resumed, turn_id=stale.turn_id))

    def test_target_approval_and_private_state_are_untouched_by_an_independent_helper(self):
        requester, target = self.assign("A", "B")
        state = AgentState(session_id=target.actor_session_key, reply_id="target-reply")
        state.append_context("B", [ToolCallBlock(
            name="save", input="{}", id="target-call", state=ToolCallState.ASKING,
        )])
        tag_reply(state, target)
        self.db.finish_job(target, "waiting_approval", state)
        checkpoint = self.db.load(target.actor_session_key)
        self.park(requester)
        helper = self.db.claim_job(self.helper().job_id)
        self.assertNotEqual(helper.actor_session_key, target.actor_session_key)
        self.db.finish_assistance(helper, self.result)
        self.assertEqual(self.db.get_job(target.job_id).status, "waiting_approval")
        self.assertEqual(self.db.load(target.actor_session_key), checkpoint)
        self.assertEqual(self.db.interactions.for_job(target.job_id)[0].status, "pending")
        self.assertEqual(self.db.get_job(requester.job_id).status, "queued")

    def test_cancelling_only_requester_does_not_abandon_an_active_helper_or_block_other_work(self):
        requester, other = self.assign("A", "C")
        self.park(requester)
        helper = self.db.claim_job(self.helper().job_id)
        self.db.cancel_job(self.db.get_job(requester.job_id))
        self.assertTrue(self.db.get_job(helper.job_id).cancel_requested)
        self.assertFalse(self.db.load(requester.actor_session_key).has_awaiting_tool_calls())
        self.db.finish_assistance(helper, self.result)
        self.assertEqual(self.db.get_job(requester.job_id).status, "cancelled")
        self.assertEqual(self.db.get_job(other.job_id).status, "running")
        self.assertEqual(self.db.pending_jobs(), [])
        self.db.finish_job(other, "succeeded")
        self.assertEqual(self.db.get_job(requester.root_job_id).status, "interrupted")

    def test_dependency_on_requester_and_simultaneous_reverse_wait_are_blocked(self):
        a, b = self.assign("A", "B")
        self.park(a)
        self.park(b, "a")
        resumed = self.db.claim_job(b.job_id)
        self.assertEqual(self.db.assistance_result(resumed)[1].status, "blocked")
        helper = self.db.claim_job(self.helper().job_id)
        with self.assertRaises(JobConflict):
            self.park(helper, "a")
        with self.assertRaises(JobConflict):
            self.db.send_mail(helper, self.room, "B", "not a report", "spoof", final_delivery=True)
        self.db.finish_assistance(helper, self.result)
        self.assertEqual(self.db.get_job(a.job_id).status, "queued")

    def test_plan_reverse_dependency_does_not_issue_assistance_or_advance_the_step(self):
        a, = self.assign("A", mode="plan")
        self.park(a)
        self.assertFalse(any(j.is_assistance for j in self.db.pending_jobs()))
        resumed = self.db.claim_job(a.job_id)
        self.assertEqual(self.db.assistance_result(resumed)[1].status, "blocked")
        self.assertEqual([s.status for s in self.db.plans.get(a.root_job_id).steps], ["dispatched", "pending"])

    def test_root_budget_and_rejected_routes_do_not_leave_orphan_waits(self):
        a, c = self.assign("A", "C")
        policy = replace(self.policy, max_requests=1)
        self.park(a, policy=policy)
        self.park(c, policy=policy)
        resumed = self.db.claim_job(c.job_id)
        self.assertEqual(self.db.assistance_result(resumed)[1].status, "blocked")
        self.assertFalse(self.db.assistance_available(resumed, policy))
        self.assertEqual(self.helper().payload["requester_job_id"], a.job_id)
        self.park(resumed, agent="a", call="untrusted")
        retry = self.db.claim_job(c.job_id)
        self.assertEqual(self.db.assistance_result(retry)[1].status, "blocked")

    def test_root_cancel_fences_running_helper(self):
        a, = self.assign("A")
        self.park(a)
        helper = self.db.claim_job(self.helper().job_id)
        root = self.db.get_job(a.root_job_id)
        self.db.cancel_job(root)
        self.assertEqual(self.db.get_job(a.job_id).status, "cancelled")
        self.assertTrue(self.db.get_job(helper.job_id).cancel_requested)
        self.assertFalse(self.db.load(a.actor_session_key).has_awaiting_tool_calls())
        self.db.finish_assistance(helper, self.result)
        self.assertEqual(self.db.get_job(root.job_id).status, "cancelled")
        self.assertEqual(self.db.pending_jobs(), [])

    def test_cancel_queued_helper_returns_failure_to_original_caller(self):
        a, = self.assign("A")
        self.park(a)
        self.db.cancel_job(self.helper())
        resumed = self.db.claim_job(a.job_id)
        self.assertEqual(self.db.assistance_result(resumed)[1].status, "failed")

    def test_timeout_before_expiry_of_renewed_lease_rejects_late_delivery(self):
        a, = self.assign("A")
        self.park(a)
        helper = self.db.claim_job(self.helper().job_id)
        self.db.recover_jobs(now=helper.payload["deadline"] + .1)
        self.assertFalse(self.db.finish_assistance(helper, self.result))
        resumed = self.db.claim_job(a.job_id)
        self.assertEqual(self.db.assistance_result(resumed)[1].status, "failed")
        self.db.finish_job(resumed, "succeeded")
        self.assertEqual(self.db.get_job(a.root_job_id).status, "succeeded")

    async def test_scoped_attachment_grant_is_explicit_and_revoked_after_completion(self):
        a, b = self.assign("A", "B")
        private = await self.db.artifacts.save(a, "r", "x", "query", "private")
        shared = await self.db.artifacts.save(a, "r", "y", "query", "shared", scope=ArtifactScope.USER)
        hidden = await self.db.artifacts.save(b, "r", "z", "query", "target-private")
        self.park(a, attachments=(hidden.result_id,))
        a = self.db.claim_job(a.job_id)
        self.assertEqual(self.db.assistance_result(a)[1].status, "blocked")
        self.park(a, call="ok", attachments=(private.result_id,))
        helper = self.db.claim_job(self.helper().job_id)
        self.assertEqual(self.db.artifacts.visible(helper), [private])
        self.assertEqual(await self.db.artifacts.aread(helper, private.result_id), "private")
        with self.assertRaises(ArtifactError):
            self.db.artifacts.get(b, private.result_id)
        for item in (shared, hidden):
            with self.assertRaises(ArtifactError):
                self.db.artifacts.get(helper, item.result_id)
        with self.assertRaises(ArtifactError):
            await self.db.artifacts.save(helper, "r", "h", "query", "new")
        self.db.finish_assistance(helper, self.result)
        with self.assertRaises(ArtifactError):
            self.db.artifacts.get(helper, private.result_id)
