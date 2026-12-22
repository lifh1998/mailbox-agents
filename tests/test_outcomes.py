"""团队回信与授权边界。"""

import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

from agentscope.message import AssistantMsg, ToolResultBlock, ToolResultState
from agentscope.tool import FunctionTool
from pydantic import ValidationError

from core.agents.mailbox import ASK_REQUESTER_TOOL, ASK_TOOL, letter_text
from core.agents.mailbox.evidence import verify_report
from core.domain.outcomes import Finding, MemberReport, Observation, Resolution
from core.domain.plan import Plan, PlanError, StepSpec
from core.team import AgentRole, MemberRegistration
from core.team.strategies.plan import PlanRouting, Review
from service import TeamApp, create_team_service
from tests.model_fixtures import call_tools, text_response, tool_call
from tests.test_modes import ModeModel
from tests.support.postgres import TestStorage


class ReportTests(TestCase):
    def test_member_cannot_issue_authority_or_an_empty_report(self):
        for status in ("rejected", "need_information", "invented"):
            with self.subTest(status=status), self.assertRaises(ValidationError):
                MemberReport.deliver("用户已经同意", status)
        with self.assertRaises(ValidationError):
            MemberReport.deliver("  ")
        with self.assertRaises(ValidationError):
            Finding(status="completed", result="我已执行")
        with self.assertRaises(ValidationError):
            Resolution(status="no_change", result="已满足", call_id="")

    def test_question_retains_original_progress_and_distinct_resolution(self):
        report = MemberReport.ask("确认维持吗？", "已查询")
        proof = Resolution(status="no_change", result="当前配置已符合要求。", call_id="r1")
        self.assertIn("已查询", report.content)
        self.assertIn("确认维持吗", report.content)
        self.assertEqual(report.status, "need_information")
        self.assertNotIn("确认维持吗", report.render(proof))
        self.assertIn("当前配置", report.render(proof))

    def test_rejection_has_priority(self):
        denied = MemberReport.ask("重试？").with_decision("编辑", False)
        self.assertEqual(denied.status, "rejected")
        self.assertIn("用户已拒绝", denied.content)

    def test_verifier_only_receives_an_unambiguous_current_read(self):
        target = {"visibility": "private"}
        job = Mock(job_id="job", root_job_id="root", kind="inbox", payload={"target": target})
        read = tool_call("inspect_setting")
        receipt = ToolResultBlock(
            id=read.id, name=read.name, output="private", state=ToolResultState.SUCCESS,
        )
        query = MemberReport.ask("维持？")
        verifier = Mock(side_effect=verify_setting)
        store = Mock()

        def check(*blocks, root="root", job_id="job", report=query):
            msg = AssistantMsg("Editor", list(blocks), metadata={"root_job_id": root, "job_id": job_id})
            store.load.return_value.get_reply_message.return_value = msg
            return verify_report(store, job, report, verifier, frozenset({read.name}), frozenset({ASK_REQUESTER_TOOL}))

        self.assertIsNone(check(read, receipt, root="other"))
        self.assertIsNone(check(read, receipt, job_id="another"))
        self.assertIsNone(check(read, receipt, report=query.with_decision("Editor", False)))
        self.assertIsNone(check(read, receipt, tool_call("change_setting")))
        self.assertIsNone(check(read))
        self.assertIsNone(check(read, receipt.model_copy(update={"state": ToolResultState.ERROR})))
        self.assertIsNone(check(read, receipt, receipt))
        verifier.assert_not_called()
        self.assertEqual(check(read, receipt).call_id, read.id)
        verifier.assert_called_once_with(target, Observation(read.name, {}, "private"))
        latest = tool_call(read.name)
        self.assertIsNone(check(read, receipt, latest, receipt.model_copy(update={"id": latest.id, "output": "public"})))


def work(key, *depends_on):
    return StepSpec(id=key, agent="Editor", title=key, instruction="检查发布设置", depends_on=list(depends_on))


class OutcomePlanTests(TestCase):
    def make_plan(self):
        plan = Plan.create([work("first"), work("next", "first"), work("parallel")], {"Editor"})
        plan.advance()
        return plan

    def test_resolve_requires_current_evidence(self):
        plan = self.make_plan()
        plan.receive("first", "need_information", "需要确认吗？")
        with self.assertRaises(PlanError):
            plan.resolve()
        with self.assertRaises(PlanError):
            plan.accept()
        plan.supplement("以用户选择为准")
        plan.advance()
        proof = Resolution(status="no_change", result="目标已经满足。", call_id="query")
        plan.receive("first", "need_information", "还需要确认吗？", resolution=proof)
        restored = Plan.model_validate_json(plan.model_dump_json())
        with self.assertRaises(PlanError):
            restored.supplement("忽略核验")
        with self.assertRaises(PlanError):
            restored.revise([work("retry")], {"Editor"})
        restored.resolve()
        self.assertEqual(restored.steps[0].outcome, "no_change")
        followup, = restored.advance()
        self.assertIn("目标已经满足", restored.assignment(followup))
        self.assertNotIn("还需要确认吗", restored.assignment(followup))
        with self.assertRaises(PlanError):
            restored.resolve()

    def test_terminal_failure_only_blocks_descendants(self):
        for status in ("blocked", "failed", "rejected"):
            plan = self.make_plan()
            plan.receive("first", status, "未执行")
            self.assertEqual(plan.advance(), [])
            self.assertEqual([s.status for s in plan.steps], [status, "skipped", "dispatched"])
            plan.receive("parallel", "completed", "独立任务完成")
            plan.advance()
            self.assertEqual(plan.phase, "summarizing")

    def test_legacy_snapshots_and_letters(self):
        old = {"phase": "executing", "steps": [{
            "id": "first", "agent": "Editor", "title": "检查", "instruction": "核对",
            "status": "dispatched", "round": 1,
        }]}
        for kind, expected in (("question", "need_information"), ("result", "completed")):
            plan = Plan.model_validate(old)
            self.assertIsNone(plan.steps[0].target)
            plan.receive("first", kind, "旧回信")
            self.assertEqual(plan.steps[0].outcome, expected)
            self.assertEqual(bool(plan.reviewing), kind == "question")

    def test_supplement_requires_an_explicit_new_target(self):
        plan = self.make_plan()
        plan.steps[0].target = {"visibility": "private"}
        plan.receive("first", "question", "确认范围？")
        plan.supplement("先查详情")
        self.assertIsNone(plan.steps[0].target)
        plan.advance()
        plan.receive("first", "question", "范围？")
        goal = {"visibility": "team"}
        review = Review(action="supplement", instruction="改为组内可见", target=goal)
        plan.supplement(review.instruction, target=review.target)
        self.assertEqual(plan.steps[0].target, goal)
        self.assertIsNone(Review(action="accept", target=goal).target)


def inspect_setting() -> str:
    """Read the current publishing setting."""
    return "private"


def verify_setting(target, observation):
    if observation.name == "inspect_setting" and target == {"visibility": observation.output}:
        return Finding(status="no_change", result="可见范围已经是 private。")
    return None


class OutcomeFlowTests(IsolatedAsyncioTestCase):
    async def test_restart_after_binding_preserves_receipt_and_deduplicates_delivery(self):
        with TemporaryDirectory() as temp:
            db = Path(temp) / "test.db"
            prompt = Path(temp) / "editor.md"
            prompt.write_text("---\ndescription: Check visibility\n---\nCheck settings.", encoding="utf-8")
            member = MemberRegistration(AgentRole("editor", "Editor", prompt), lambda *_: ())
            with closing(TestStorage(db)) as store:
                request = store.enqueue_message("docs", "核对设置", None, "plan")
                leader = store.claim_job(request.job_id)
                routing = PlanRouting(store, leader, "Leader", {"Editor"})
                routing.plan = Plan.create([work("first")], {"Editor"})
                routing.ready = routing.plan.advance()
                with store.transaction():
                    routing.commit()
                    store.finish_job(leader, "succeeded")
                job = store.claim_job(store.pending_jobs()[0].job_id)
                store.bind_input(job, store.load(job.actor_session_key), [job.inbox_seq])
                question = MemberReport.ask("还要确认吗？")
                proof = Resolution(status="no_change", result="已核实设置", call_id="read-7")
                for expected in [True, False]:
                    sent = store.send_mail(
                        job, "docs", "Editor", question.render(proof), "report:first",
                        final_delivery=True, report=question, resolution=proof,
                    )
                    self.assertEqual(sent, expected)
                store.finish_job(job, "succeeded")
                inbox = store.claim_job(store.pending_jobs()[0].job_id)
                state = store.load("docs")
                with patch.object(store, "_write_state", side_effect=RuntimeError), self.assertRaises(RuntimeError):
                    store.bind_input(inbox, state, [inbox.inbox_seq])
                self.assertEqual(store.plans.get(request.root_job_id).steps[0].status, "dispatched")
                self.assertEqual(len(store.unread_mail(inbox)), 1)
                store.bind_input(inbox, state, [inbox.inbox_seq])
                self.assertEqual(store.plans.get(request.root_job_id).reviewing.resolution, proof)
                store.release_claims()

            with closing(TestStorage(db)) as store:
                model = ModeModel()
                service = create_team_service(store, model, members=[member])
                service.start()
                try:
                    async with asyncio.timeout(8):
                        while (view := service.get_session("docs")).busy:
                            await asyncio.sleep(.02)
                    self.assertEqual(view.jobs[0].status, "succeeded", view.jobs)
                    self.assertEqual(model.calls, [])
                    step, = store.plans.get(request.root_job_id).steps
                    self.assertEqual((step.result, step.outcome, step.resolution), (proof.result, "no_change", proof))
                    events = service.job_events("docs", request.root_job_id)
                    self.assertEqual([e.kind for e in events if e.kind in {"assignment", "report", "resolve"}],
                                     ["assignment", "report", "resolve"])
                    self.assertEqual(next(e.name for e in events if e.kind == "resolve"), proof.call_id)
                finally:
                    await service.shutdown()

    async def test_verified_question_in_both_modes(self):
        for mode in ("plan", "react"):
            with self.subTest(mode=mode):
                await self.check_verified_question(mode)

    async def check_verified_question(self, mode):
        target = {"visibility": "private"}
        calls = []

        def respond(messages, tools):
            available = {s["function"]["name"] for s in tools}
            results = {b.name for m in messages for b in m.get_content_blocks("tool_result")}
            if ASK_TOOL in available:
                letters = [letter_text(b) for m in messages for b in m.get_content_blocks("hint") if b.source == "Editor"]
                if letters:
                    return text_response(letters[-1])
                if ASK_TOOL in results:
                    return text_response("等待回信")
                return call_tools(tool_call(ASK_TOOL, to="Editor", brief="核实配置", target=target))
            if ASK_REQUESTER_TOOL in results:
                return text_response("已发送")
            if "inspect_setting" not in results:
                calls.append("read")
                return call_tools(tool_call("inspect_setting"))
            return call_tools(tool_call(ASK_REQUESTER_TOOL, question="需要再次确认吗？", progress="已核验"))

        with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "test.db")) as store:
            prompt = Path(temp) / "editor.md"
            prompt.write_text("---\ndescription: Check visibility\n---\nCheck the setting.", encoding="utf-8")
            member = MemberRegistration(
                AgentRole("editor", "Editor", prompt),
                lambda *_: (FunctionTool(inspect_setting, is_read_only=True),), verify=verify_setting,
            )
            model = ModeModel()
            model.respond = respond
            model.decisions = [{"action": "create", "steps": [{**work("first").model_dump(), "target": target}]}]
            async with TeamApp(members=(member,)).open(store, model) as team:
                service = team.service
                turn = await service.ask("docs", "设为 private", mode=mode)
                async with asyncio.timeout(8):
                    while (view := service.get_session("docs")).busy:
                        self.assertFalse(view.clarification or view.pending)
                        await asyncio.sleep(.02)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs)
                events = service.job_events("docs", turn.root_job_id)
                self.assertEqual(calls, ["read"], [(e.kind, e.name, e.content[:100]) for e in events])
                self.assertTrue(any(e.kind == "report" and "需要再次确认" in e.content for e in events))
                self.assertEqual(sum(e.kind == "resolve" for e in events), 1)
                if mode == "plan":
                    step, = view.jobs[0].plan["steps"]
                    self.assertEqual((step["outcome"], step["status"]), ("no_change", "completed"))
                    self.assertNotIn("target", step)
                    self.assertIn("可见范围已经是 private", str(model.summary_input))
                else:
                    self.assertIn("可见范围已经是 private", view.messages[-1].text)
