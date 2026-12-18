"""用公开执行项验证关联关系，不依赖当前成员内存和自然语言。"""

import json
from unittest import TestCase
from unittest.mock import Mock

from agentscope.message import ToolResultBlock, ToolResultState

from core.agents.mailbox.evidence import operation_outcome
from core.domain.coordination import DelegationPolicy, ExecutionContext
from core.domain.identity import member_key
from core.domain.jobs import Job
from core.domain.operations import BatchPolicy, Operation, OperationBatch
from core.domain.outcomes import ExecutionOutcome, MemberReport
from core.domain.plan import Plan, StepSpec
from core.team.strategies.react import Assignment, LeaderRouting


def item(key, kind="inbox", *, member="Editor", reply=None, root="docs", bound=True, **payload):
    return Job(
        job_id=key, kind=kind, root_job_id=root, conversation_id="chat",
        actor_session_key="chat" if member is None else member_key("chat", member),
        status="succeeded" if bound else "queued", turn_id=key, input_json=json.dumps(payload),
        inbox_seq=None, reply_id=reply, attempts=1, input_bound=bound, last_error=None,
        cancel_requested=False, owner_id=None, lease_until=None, effect_committed=False,
    )


def result(key, source, state, *, bound=True):
    report = MemberReport.from_outcome(ExecutionOutcome(state=state, detail="文档 " + key))
    return item(key, member=None, bound=bound, source_job_id=source, report_kind=report.status,
                report=report.model_dump())


class CoordinationTests(TestCase):
    def setUp(self):
        self.first = item("first", reply="r1", assignment_no=1, target={"id": 11})
        self.second = item("second", reply="r2", assignment_no=2, target={"id": 12})
        self.batch = [
            self.first, self.second,
            item("d2", "decision", reply="r2", approved=False),
            item("d1", "decision", reply="r1", approved=True),
        ]

    def view(self, *jobs):
        return ExecutionContext.from_jobs(self.first, jobs)

    def test_out_of_order_merged_mail_and_unread_replies(self):
        pending = self.view(*self.batch, result("B", "d2", "rejected"), result("A", "d1", "succeeded", bound=False))
        self.assertEqual([a.status for a in pending.assignments], ["pending", "rejected"])
        self.assertIn("等待", pending.receipt())
        self.assertNotIn("文档 A", pending.receipt())
        finished = self.view(*self.batch, result("B", "d2", "rejected"), result("A", "d1", "succeeded"))
        self.assertEqual([a.status for a in finished.assignments], ["completed", "rejected"])
        self.assertIn("文档 A", finished.receipt())
        self.assertIn("文档 B", finished.receipt())
        self.assertNotIn("等待", finished.receipt())
        self.assertNotIn("id", finished.prompt())

    def test_explicit_review_questions_and_other_work_keep_delegation_open(self):
        for extra in (item("old"), item("read", assignment_no=2),
                      item("review", assignment_no=2, target={"id": 12}, review_required=True)):
            self.assertIsNone(self.view(self.first, result("A", "first", "succeeded"), extra).receipt())
        question = item("ask", member=None, source_job_id="second", report_kind="need_information")
        view = self.view(self.first, self.second, result("A", "first", "rejected"), question)
        self.assertIsNone(view.receipt())
        self.assertIn("待补充", view.prompt())
        self.assertTrue(DelegationPolicy(view).allows(self.first.member_name, {"id": 12}, "补充"))
        self.assertFalse(DelegationPolicy(view).allows(self.first.member_name, {"id": 11}, "换编号重做"))

    def test_no_cross_root_association_or_accidental_deduplication(self):
        old = item("prior", root="other", reply="r1", target={"id": 15})
        view = self.view(self.first, old, item("legacy"))
        self.assertEqual(len(view.assignments), 2)
        self.assertIsNone(view.receipt())
        policy = DelegationPolicy(view)
        self.assertFalse(policy.allows(self.first.member_name, {"id": 11}, "换说法"))
        self.assertTrue(policy.allows(self.first.member_name, {"id": 15}, "独立目标"))
        self.assertTrue(policy.allows("Another", {"id": 11}, "独立成员"))

    def test_two_distinct_targets_using_the_default_number_and_one_duplicate(self):
        draft = [
            Assignment(to="Editor", brief="发布第一份", target={"id": 11}),
            Assignment(to="Editor", brief="发布第二份", target={"id": 12}),
            Assignment(to="Editor", brief="第一份再发布", target={"id": 11}, assignment_no=3),
        ]
        planned = LeaderRouting._distinct(draft, self.view())
        self.assertEqual([a.target for a in planned], [{"id": 11}, {"id": 12}])
        self.assertEqual([a.assignment_no for a in planned], [1, 2])

    def test_grouping_never_removes_dependencies_or_independent_delivery_requirements(self):
        a = StepSpec(id="a", title="发布 A", agent="Editor", instruction="A", target={"id": 1})
        b = StepSpec(id="b", title="发布 B", agent="Editor", instruction="B", target={"id": 2})
        policy = BatchPolicy(frozenset({"Editor"}))
        for change in ({"depends_on": ["a"]}, {"separate_delivery": True}, {"review_required": True}):
            plan = Plan.create([a, b.model_copy(update=change)], {"Editor"})
            plan.group_independent(policy)
            self.assertEqual(len(plan.steps), 2)
        mixed = StepSpec(id="both", title="两项", agent="Editor", instruction="发布",
                         targets=[{"id": 1}, {"id": 2}])
        after = b.model_copy(update={"depends_on": ["both"]})
        plan = Plan.create([mixed, after], {"Editor"})
        self.assertEqual([s.id for s in plan.advance()], ["both"])
        plan.receive("both", "rejected", "一项拒绝，另一项成功")
        self.assertFalse(plan.advance())
        self.assertEqual(plan.steps[1].status, "skipped")

    def test_batch_rejects_unregistered_tools_and_repeated_resources(self):
        def operation(goal):
            return Operation("publish", goal, (str(goal["id"]),))

        targets = [{"id": 1, "version": 1}, {"id": 1, "version": 2}]
        with self.assertRaises(ValueError):
            OperationBatch.build("job", targets, operation, frozenset({"publish"}))
        with self.assertRaises(ValueError):
            OperationBatch.build("job", targets, operation, frozenset({"edit"}))

    def test_approval_effect_needs_matching_receipt(self):
        store = Mock()
        job = item("d", "decision", reply="r1", approved=True, tool_calls={"x": "edit"})
        msg = store.load.return_value.get_reply_message.return_value
        msg.id = "r1"
        store.load.return_value.context = [msg]
        msg.metadata = {"root_job_id": "docs", "job_id": "d"}
        for call_id, name, state, expected in [
            ("x", "edit", ToolResultState.SUCCESS, "succeeded"),
            ("x", "edit", ToolResultState.ERROR, "failed"),
            ("z", "edit", ToolResultState.SUCCESS, "unconfirmed"),
            ("x", "other", ToolResultState.SUCCESS, "unconfirmed"),
        ]:
            msg.content = [ToolResultBlock(id=call_id, name=name, output="sensitive", state=state)]
            outcome = operation_outcome(store, job, frozenset({"edit"}))
            self.assertEqual(outcome.state, expected)
            self.assertNotIn("sensitive", outcome.render())
        msg.id = "different"
        self.assertEqual(operation_outcome(store, job, frozenset({"edit"})).state, "unconfirmed")
