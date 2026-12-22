"""协助只作为原分工的进度投影。快照和模型输入均不携带协助正文。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agentscope.message import ToolCallBlock, ToolCallState
from agentscope.state import AgentState

from core.agents.snapshots import AgentSnapshot
from core.agents.state import read_pause, tag_reply
from core.domain.assistance import ASSIST_TOOL, AssistanceRequest, AssistanceResult, CommunicationPolicy
from core.domain.coordination import ExecutionContext
from core.domain.identity import MemberIdentity, conversation_key, member_key
from core.domain.plan import Plan, StepSpec
from core.session.queries import SessionQueries
from tests.support.postgres import TestStorage


class AssistanceViewTests(TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "view.db"
        self.store = self.enterContext(closing(TestStorage(path)))
        self.room = conversation_key("alice", "room")
        self.other = conversation_key("bob", "room")
        self.store.bind_roles((
            MemberIdentity("a", "调度员", "调度员"),
            MemberIdentity("b", "分析员", "分析员"),
        ))
        self.policy = CommunicationPolicy(mode="controlled", routes={"a": ["b"]})
        self.queries = SessionQueries(self.store, AgentSnapshot.reader(self.store))

    def assign(self, mode):
        request = self.store.enqueue_message(self.room, "检查", None, mode)
        self.root = request.root_job_id
        leader = self.store.claim_job(request.job_id)
        if mode == "plan":
            plan = Plan.create([
                StepSpec(id="s1", title="检查", agent="调度员", instruction="工作内容",
                         assistance={"enabled": True, "allowed_agents": ["b"]}),
            ], {"调度员", "分析员"}, assistance_routes={"调度员": frozenset({"b"})})
            plan.advance()
            self.store.save_execution_plan(leader, plan, "Leader")
        self.store.send_mail(
            leader, member_key(self.room, "调度员"), "Leader", "工作内容", "plan:s1:1" if mode == "plan" else "assign:a",
            step_id="s1" if mode == "plan" else None, assignment_no=1 if mode == "react" else None,
        )
        self.store.finish_job(leader, "succeeded")
        self.requester_id = self.store.pending_jobs()[0].job_id

    def request(self, call="ask", agent="b"):
        job = self.store.claim_job(self.requester_id)
        request = AssistanceRequest(agent=agent, objective="仅协助方可见的目标")
        state = AgentState(session_id=job.actor_session_key, reply_id="reply")
        state.append_context(job.member_name, [ToolCallBlock(
            name=ASSIST_TOOL, input=request.model_dump_json(), id=call, state=ToolCallState.SUBMITTED,
        )])
        tag_reply(state, job)
        self.store.park_assistance(job, state, read_pause(state, "assistance"), request, self.policy)

    def test_plan_wait_and_blocked_response_do_not_advance_a_step(self):
        self.assign("plan")
        self.request()
        helper, = self.store.pending_jobs()
        snapshot = self.queries.get_session(self.room)
        self.assertTrue(snapshot.busy)
        self.assertIsNone(snapshot.pending)
        self.assertIsNone(snapshot.clarification)
        root, = snapshot.jobs
        row, = root.assistance
        self.assertEqual((row.requester, row.helper, row.step_id, row.status), ("调度员", "分析员", "s1", "queued"))
        self.assertEqual(row.requester_job_id, self.requester_id)
        step, = root.plan["steps"]
        self.assertEqual(step["status"], "waiting_assistance")
        self.assertEqual(self.store.plans.get(self.root).steps[0].status, "dispatched")
        context = ExecutionContext.from_jobs(helper, self.store.children(helper))
        self.assertEqual(len(context.assignments), 1)
        self.assertIn("等待分析员的只读协助", context.prompt())
        self.assertNotIn("仅协助方", context.prompt())
        claimed = self.store.claim_job(helper.job_id)
        detail = self.queries.get_job(self.room, self.root)
        self.assertEqual(detail.assistance[0].status, "running")
        self.assertIsNone(self.queries.get_job(self.room, helper.job_id).actor_session_key)
        self.assertNotIn("assist-", detail.model_dump_json())
        self.store.finish_assistance(claimed, AssistanceResult(status="blocked", content="内部回执正文"))
        snapshot = self.queries.get_session(self.room)
        self.assertEqual(snapshot.jobs[0].assistance[0].status, "blocked")
        self.assertEqual(snapshot.jobs[0].plan["steps"][0]["status"], "dispatched")
        self.assertNotIn("内部回执正文", snapshot.model_dump_json())
        self.assertNotIn("仅协助方", snapshot.model_dump_json())

    def test_plan_grant_and_helper_question_are_separate_from_user_input(self):
        self.assign("plan")
        view = self.queries.get_session(self.room)
        root, = view.jobs
        self.assertEqual(root.plan["steps"][0]["assistance"], {"enabled": True, "allowed_agents": ["b"]})
        self.assertEqual(root.assistance, [])
        self.assertNotIn("工作内容", view.model_dump_json())

        self.request()
        helper, = self.store.pending_jobs()
        self.store.finish_assistance(
            self.store.claim_job(helper.job_id),
            AssistanceResult(status="need_information", content="请补充内部筛选条件"),
        )
        view = self.queries.get_session(self.room)
        self.assertTrue(view.busy)
        self.assertIsNone(view.pending)
        self.assertIsNone(view.clarification)
        root, = view.jobs
        row, = root.assistance
        self.assertEqual((row.helper, row.requester, row.status), ("分析员", "调度员", "need_information"))
        self.assertEqual(root.plan["steps"][0]["status"], "dispatched")
        detail = self.queries.get_job(self.room, self.root)
        self.assertEqual(detail.plan, root.plan)
        self.assertEqual(detail.assistance, root.assistance)
        for result in (view, detail):
            self.assertNotIn("请补充内部筛选条件", result.model_dump_json())
            self.assertNotIn("仅协助方", result.model_dump_json())
        self.assertIsNone(self.queries.get_job(self.other, self.root))
        self.assertIsNone(self.queries.job_events(self.other, self.root))

    def test_react_reuse_history_is_scoped_and_only_scans_snapshot_roots(self):
        self.assign("react")
        self.request()
        helper = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.store.finish_assistance(helper, AssistanceResult(status="completed", content="核验完成"))
        self.request("reuse")
        self.request("deny", "unknown")
        self.store.finish_job(self.store.claim_job(self.requester_id), "succeeded")
        history = self.queries.get_job(self.room, self.root)
        self.assertEqual([entry.status for entry in history.assistance], ["completed", "completed", "blocked"])
        self.assertEqual([entry.reused for entry in history.assistance], [False, True, False])
        self.assertTrue(all(entry.assignment_no == 1 for entry in history.assistance))
        self.assertEqual(history.assistance[-1].helper, "未授权专家")
        self.assertEqual(history.children, [])
        self.assertIsNone(self.queries.get_job(self.other, self.root))
        self.assertEqual(self.store.assistance_for(self.other, (self.root,)), {})
        for _ in range(9):
            job = self.store.enqueue_message(self.room, "新任务", None)
            self.store.finish_job(self.store.claim_job(job.job_id), "succeeded")
        with patch.object(self.store, "assistance_for", wraps=self.store.assistance_for) as query:
            recent = self.queries.get_session(self.room)
            query.assert_called_once_with(self.room, tuple(root.job_id for root in recent.jobs))
            self.assertEqual(len(recent.jobs), 8)
            self.assertNotIn(self.root, query.call_args.args[1])
        self.assertEqual(self.queries.get_job(self.room, self.root).assistance, history.assistance)

    def test_cancelled_assistance_is_visible_after_stop(self):
        self.assign("react")
        self.request()
        self.store.cancel_job(self.store.get_job(self.root))
        view = self.queries.get_session(self.room)
        self.assertFalse(view.busy)
        self.assertEqual(view.jobs[0].assistance[0].status, "cancelled")
