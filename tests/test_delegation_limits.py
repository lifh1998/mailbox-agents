"""ReAct 分工编号、断点重放和跨轮委派上限。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from agentscope.message import ToolResultBlock

from core.adapters.sqlite import SQLiteStorage
from core.agents.mailbox import ASK_LEADER_TOOL, ASK_TOOL, REPORT_TOOL, member_key
from core.agents.mailbox.tools import assignment_key
from core.agents.mailbox.turn import DeliveryError
from core.domain.coordination import AssignmentState, ExecutionContext
from core.domain.jobs import JobConflict
from core.team import AgentRole, MemberRegistration, create_team_service
from core.team.strategies.react import Assignment, LeaderRouting
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class AssignmentNumberTests(TestCase):
    def test_overlap_is_order_independent_and_exact_batch_replays_are_idempotent(self):
        a, b = {"id": "A"}, {"id": "B"}
        single = Assignment(to="Editor", brief="A", target=a)
        batch = Assignment(to="Editor", brief="A and B", targets=[a, b])
        for draft in ([single, batch], [batch, single]):
            with self.assertRaisesRegex(DeliveryError, "目标.*重叠"):
                LeaderRouting._distinct(draft, ExecutionContext(()))
        self.assertEqual(LeaderRouting._distinct([batch, batch], ExecutionContext(())), [batch])
        prior = AssignmentState(member="Editor", number=1, target=None, targets=(a, b), review_required=False,
                                query_key=None, status="completed", outcome=None)
        self.assertEqual(LeaderRouting._distinct([batch], ExecutionContext((prior,))), [])
        other = single.model_copy(update={"to": "Another"})
        self.assertEqual(LeaderRouting._distinct([batch, other], ExecutionContext(())), [batch, other])
        self.assertEqual(batch.targets, [a, b])

    def test_distinct_queries_get_different_numbers_but_retries_share_one(self):
        for number in ({}, {"assignment_no": 4}):
            with self.subTest(number=number):
                draft = [
                    Assignment(to="Editor", brief="Read A", **number),
                    Assignment(to="Editor", brief="Read B", **number),
                    Assignment(to="Editor", brief="Read   B", review_required=True, **number),
                    Assignment(to="Other", brief="Read A", **number),
                ]
                result = LeaderRouting._distinct(draft, ExecutionContext(()))
                first = number.get("assignment_no", 1)
                self.assertEqual([item.assignment_no for item in result], [first, first + 1, first])
                self.assertTrue(result[1].review_required)
                self.assertEqual(draft[1].assignment_no, first)

    def test_two_workers_share_the_last_slot(self):
        with TemporaryDirectory() as folder, patch("core.domain.coordination.MAX_REACT_ASSIGNMENTS", 3):
            path = Path(folder) / "workers.db"
            with closing(SQLiteStorage(path)) as store:
                root = store.enqueue_message("docs", "Review", None)
                leader = store.claim_job(root.job_id)
                for name in ("A", "B"):
                    store.send_mail(leader, member_key("docs", name), "Leader", "Review", assignment_key(name, 1))
                store.finish_job(leader, "succeeded")
                for item in store.pending_jobs():
                    member = store.claim_job(item.job_id)
                    store.send_mail(member, "docs", member.member_name, "OK", f"report:{item.job_id}", final_delivery=True)
                    store.finish_job(member, "succeeded")
                replies = store.pending_jobs()
            ready = Barrier(2, timeout=5)

            def follow_up(reply):
                with closing(SQLiteStorage(path)) as worker:
                    ready.wait()
                    # 对同一角色串行领取，两条连接打开时看到的剩余额度相同。
                    with worker.transaction():
                        job = worker.claim_job(reply.job_id)
                        try:
                            return worker.send_mail(job, member_key("docs", "C"), "Leader", "Check", reply.job_id)
                        except JobConflict:
                            return False
                        finally:
                            worker.finish_job(job, "succeeded")

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(follow_up, replies), [True, False])
            with closing(SQLiteStorage(path)) as reader:
                self.assertEqual(sum(j.is_member for j in reader.children(root)), 3)
                self.assertEqual(sum(reader.has_delivery(r, r.job_id) for r in replies), 1)

    def test_full_budget_after_restart_allows_replay_and_expert_reports(self):
        with TemporaryDirectory() as folder, patch("core.domain.coordination.MAX_REACT_ASSIGNMENTS", 1):
            path = Path(folder) / "jobs.db"
            dest = member_key("docs", "Editor")
            key = assignment_key("Editor", 1)
            with closing(SQLiteStorage(path)) as store:
                task = store.enqueue_message("docs", "Review", None)
                leader = store.claim_job(task.job_id)
                self.assertTrue(store.send_mail(leader, dest, "Leader", "Review A", key))
                store.release_claims()
            with closing(SQLiteStorage(path)) as store:
                store.recover_jobs()
                leader = store.claim_job(task.job_id)
                self.assertFalse(store.send_mail(leader, dest, "Leader", "Review A", key))
                with self.assertRaisesRegex(JobConflict, "分工上限"):
                    store.send_mail(leader, dest, "Leader", "Review B", assignment_key("Editor", 2))
                self.assertFalse(store.has_delivery(leader, assignment_key("Editor", 2)))
                store.finish_job(leader, "succeeded")
                member, = store.pending_jobs()
                member = store.claim_job(member.job_id)
                self.assertTrue(store.send_mail(member, "docs", "Editor", "OK", "report", final_delivery=True))
                store.finish_job(member, "succeeded")
                response, = store.pending_jobs()
                store.finish_job(store.claim_job(response.job_id), "succeeded")
                fresh = store.enqueue_message("docs", "Review again", None)
                self.assertTrue(store.send_mail(store.claim_job(fresh.job_id), dest, "Leader", "Review A", key))


class DelegationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = SQLiteStorage(Path(folder.name) / "jobs.db")
        self.addCleanup(self.store.close)
        prompt = Path(folder.name) / "editor.md"
        prompt.write_text("---\ndescription: Review documents.\n---\nReview changes.", encoding="utf-8")
        self.member = MemberRegistration(AgentRole("editor", "Editor", prompt), lambda *_: ())

    async def run_request(self, respond, *, max_jobs=10):
        service = create_team_service(self.store, ScriptedModel(respond), members=[self.member])
        self.addAsyncCleanup(service.shutdown)
        turn = await service.ask("docs", "Review changes")
        # 逐个领取真实工作项，用有限的循环让异常追问也能稳定结束测试。
        for _ in range(max_jobs):
            pending = self.store.pending_jobs()
            if not pending:
                break
            await service.runtime.run(self.store.claim_job(pending[0].job_id))
        self.assertFalse(service.get_session("docs").busy)
        root = self.store.get_job(turn.root_job_id)
        assignments = [item for item in self.store.children(root) if item.is_member]
        return root, assignments

    async def test_two_read_only_requests_reach_one_expert(self):
        def respond(messages, tools):
            names = {tool["function"]["name"] for tool in tools}
            if REPORT_TOOL in names:
                return call_tools(tool_call(REPORT_TOOL, content="Reviewed"))
            if any(b.source == "Editor" for m in messages for b in m.get_content_blocks("hint")):
                return text_response("All done")
            return call_tools(tool_call(ASK_TOOL, to="Editor", brief="Review A"),
                              tool_call(ASK_TOOL, to="Editor", brief="Review B"))

        with patch("core.domain.coordination.MAX_REACT_ASSIGNMENTS", 2):
            root, assignments = await self.run_request(respond)
        self.assertEqual(root.status, "succeeded")
        self.assertEqual([j.payload["assignment_no"] for j in assignments], [1, 2])
        self.assertEqual(len({j.payload["query_key"] for j in assignments}), 2)
        self.assertTrue(all(self.store.has_delivery(j, f"report:{j.job_id}") for j in assignments))

    async def test_overlapping_draft_stops_before_first_delivery(self):
        def respond(messages, tools):
            return call_tools(
                tool_call(ASK_TOOL, to="Editor", brief="Review A", target={"id": "A"}),
                tool_call(ASK_TOOL, to="Editor", brief="Review A and B", targets=[{"id": "A"}, {"id": "B"}]),
            )

        with self.assertLogs("core.runtime.runner", level="ERROR"):
            root, assignments = await self.run_request(respond)
        self.assertEqual(root.status, "failed")
        self.assertIn("重叠", root.last_error)
        self.assertEqual(assignments, [])

    async def test_overlap_with_delivered_target_does_not_silently_drop_new_target(self):
        def respond(messages, tools):
            if any(t["function"]["name"] == REPORT_TOOL for t in tools):
                return call_tools(tool_call(REPORT_TOOL, content="Reviewed A"))
            if any(b.source == "Editor" for m in messages for b in m.get_content_blocks("hint")):
                return call_tools(tool_call(ASK_TOOL, to="Editor", brief="Review A and B",
                                            targets=[{"id": "A"}, {"id": "B"}], assignment_no=2))
            # 显式复核让 Leader 处理这一封交付，再提出新批次。否则纯操作回执会直接收尾。
            return call_tools(tool_call(ASK_TOOL, to="Editor", brief="Review A",
                                        target={"id": "A"}, review_required=True))

        with self.assertLogs("core.runtime.runner", level="ERROR"):
            root, assignments = await self.run_request(respond)
        self.assertEqual(root.status, "failed")
        self.assertIn("重叠", root.last_error)
        self.assertEqual([item.payload["target"] for item in assignments], [{"id": "A"}])
        self.assertEqual(assignments[0].status, "succeeded")

    async def test_repeated_questions_stop_at_root_limit_across_leader_jobs(self):
        def respond(messages, tools):
            names = {tool["function"]["name"] for tool in tools}
            if ASK_LEADER_TOOL in names:
                return call_tools(tool_call(ASK_LEADER_TOOL, question="Which version?"))
            blocks = [b for m in messages for b in m.content]
            if blocks and isinstance(blocks[-1], ToolResultBlock):
                return text_response("Waiting for a reply")
            count = sum(len(m.get_content_blocks("hint")) for m in messages)
            return call_tools(tool_call(ASK_TOOL, to="Editor", brief=f"Review version {count}"))

        with self.assertLogs("core.runtime.runner", level="ERROR"):
            with patch("core.domain.coordination.MAX_REACT_ASSIGNMENTS", 2):
                root, assignments = await self.run_request(respond)
        self.assertEqual(root.status, "failed")
        self.assertIn("分工上限", root.last_error)
        self.assertEqual([item.payload["assignment_no"] for item in assignments], [1, 2])

    async def test_over_limit_first_batch_fails_before_any_mail_is_sent(self):
        def respond(messages, tools):
            return call_tools(tool_call(ASK_TOOL, to="Editor", brief="Review A"),
                              tool_call(ASK_TOOL, to="Editor", brief="Review B"))

        with self.assertLogs("core.runtime.runner", level="ERROR"):
            with patch("core.domain.coordination.MAX_REACT_ASSIGNMENTS", 1):
                root, assignments = await self.run_request(respond)
        self.assertEqual(root.status, "failed")
        self.assertIn("分工上限", root.last_error)
        self.assertEqual(assignments, [])
