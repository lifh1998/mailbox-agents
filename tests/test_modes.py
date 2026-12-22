"""真实 AgentScope 循环和临时 PostgreSQL，模型决策由脚本提供。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import FinishedReason, StructuredResponse
from agentscope.tool import FunctionTool
from pydantic import ValidationError

from core.agents.mailbox import ASK_LEADER_TOOL, REPORT_TOOL
from core.agents.messages import public_text
from core.domain.jobs import JobConflict
from core.domain.plan import Plan, PlanError, StepSpec
from core.schemas import Answer, Decision
from core.team import MemberRegistration
from core.team.member import MEMBER_PROMPT
from core.team.strategies.plan import PlanDraft, PlanRouting, Review, WorkPlanDraft
from core.team.strategies.react import LeaderPlan
from service import SessionConflict, create_team_service
from tests.model_fixtures import (
    EXERCISE_TOOL_NAME,
    PLAN_HANDOFF,
    PLAN_MEMBER,
    ScriptedModel,
    call_tools,
    study_response,
    text_response,
    tool_call,
)
from tests.support.study.team import create_study_service
from tests.support.study.team.agents import exercise_agent
from tests.support.study.tools.plan_store import StudyStore


def exercise(minutes: int) -> str:
    """Return study data for the test member."""
    return f"练习预算 {minutes} 分钟"


def step(key, agent=exercise_agent.ROLE.name, **options):
    options.setdefault("depends_on", [])
    return dict(id=key, title=key, agent=agent, instruction="练习 12 分钟", **options)


class DomainTests(TestCase):
    def test_planner_must_declare_dependencies_and_cannot_issue_proofs(self):
        undeclared = step("later")
        del undeclared["depends_on"]
        with self.assertRaises(ValidationError):
            PlanDraft(action="create", steps=[undeclared])
        with self.assertRaises(ValidationError):
            Review(action="resolve")

    def test_only_selected_action_can_emit_work(self):
        self.assertEqual(LeaderPlan(action="direct", assignments=[{"invalid": True}]).assignments, [])
        self.assertEqual(PlanDraft(action="direct", answer="hello", steps=[step("unused")]).steps, [])
        for schema, data in (
            (WorkPlanDraft, {"action": "direct", "answer": "old response"}),
            (PlanDraft, {"action": "create", "steps": []}),
            (LeaderPlan, {"action": "delegate", "assignments": []}),
            (Review, {"action": "supplement", "instruction": "  "}),
        ):
            with self.subTest(schema=schema), self.assertRaises(ValidationError):
                schema.model_validate(data)

    def test_reassign_question_keeps_evidence_and_validates_new_graph_before_replacement(self):
        members = {exercise_agent.ROLE.name, PLAN_MEMBER}
        plan = Plan.create([StepSpec(**step("a")), StepSpec(**step("old", depends_on=["a"]))], members)
        plan.advance()
        plan.receive("a", "question", "我只能查第一部分，第二部分交给谁？")
        before = plan.model_dump()
        with self.assertRaises(PlanError):
            plan.accept()
        for invalid in ([], [step("a")], [step("new", depends_on=["a"])]):
            with self.assertRaises(PlanError):
                plan.revise([StepSpec(**s) for s in invalid], members)
            self.assertEqual(plan.model_dump(), before)
        plan.revise([StepSpec(**step("new", PLAN_MEMBER))], members)
        self.assertEqual([s.id for s in plan.advance()], ["new"])
        self.assertEqual(plan.steps[0].status, "superseded")
        self.assertEqual(plan.steps[0].result, before["steps"][0]["result"])
        plan.receive("new", "result", "已完成")
        self.assertEqual(plan.advance(), [])
        self.assertEqual(plan.phase, "summarizing")

    def test_review_accept_does_not_dispatch_annotations_or_rewrite_the_plan(self):
        for remaining in ([], [step("new")]):
            review = Review.model_validate({
                "action": "accept", "remaining": remaining, "instruction": "交付确认，无需继续。",
            })
            self.assertEqual(review.model_dump(exclude_none=True), {"action": "accept"})

    def test_review_requires_its_own_payload_and_preserves_an_explicit_replan(self):
        for action in ("clarify", "replan", "supplement", "anything"):
            with self.assertRaises(ValidationError):
                Review.model_validate({"action": action})
        self.assertEqual(Review(action="replan", remaining=[]).remaining, [])
        with self.assertRaises(ValidationError):
            Review(action="accept", clarification={"question": "是否确认？"})

    def test_secrets_are_not_copied_to_logs(self):
        data = '{"api_key":"demo-key", "password":"some text", "quantity":10}'
        self.assertEqual(public_text(data), '{"api_key":"***", "password":"***", "quantity":10}')
        self.assertNotIn("private", public_text("authorization: Bearer private"))

    def test_replan_preserves_in_flight_and_completed_steps(self):
        members = {exercise_agent.ROLE.name, PLAN_MEMBER}
        specs = [step("a", review_required=True), step("b", PLAN_MEMBER), step("c", depends_on=["a"])]
        plan = Plan.create([StepSpec(**s) for s in specs], members)
        plan.advance()
        plan.receive("a", "result", "a's result")
        plan.revise([StepSpec(**step("d", depends_on=["a", "b"]))], members)
        self.assertEqual(plan.version, 2)
        self.assertEqual([s.id for s in plan.steps], ["a", "b", "d"])
        self.assertEqual(plan.advance(), [])
        plan.receive("b", "result", "b's result")
        ready, = plan.advance()
        self.assertEqual(ready.id, "d")
        self.assertIn("a's result", plan.assignment(ready))

    def test_validate_before_any_dispatch(self):
        for specs in ([step("a"), step("a")], [step("a", depends_on=["b"])],
                      [step("a", depends_on=["b"]), step("b", depends_on=["a"])],
                      [step("a", "unknown")], []):
            with self.assertRaises(ValueError):
                Plan.create([StepSpec(**s) for s in specs], {exercise_agent.ROLE.name})

    def test_parallel_dependencies_and_rejection(self):
        specs = [step("a"), step("b", PLAN_MEMBER), step("c", depends_on=["a", "b"])]
        plan = Plan.create([StepSpec(**s) for s in specs], {exercise_agent.ROLE.name, PLAN_MEMBER})
        self.assertEqual([s.id for s in plan.advance()], ["a", "b"])
        plan.receive("a", "result", "data")
        self.assertEqual(plan.advance(), [])
        plan.receive("b", "rejected", "denied")
        self.assertEqual(plan.advance(), [])
        self.assertEqual(plan.steps[-1].status, "skipped")
        self.assertEqual(plan.phase, "summarizing")
        with self.assertRaises(ValueError):
            plan.receive("b", "result", "late")


class ModeModel(ScriptedModel):
    def __init__(self):
        super().__init__(study_response)
        self.decisions = []
        self.calls = []
        self.inputs = []
        self.checks = []
        self.check_actions = []
        self.evidence = []
        self.summary_input = []
        self.planning_answers = []

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        if structured_model.__name__ == "AnswerCheck":
            self.checks.append([m.get_text_content() for m in messages if m.role == "user"])
            return StructuredResponse(content={"action": self.check_actions.pop(0) if self.check_actions else "publish"})
        if structured_model.__name__ == "FinalAnswer":
            self.evidence.append(next(m.get_text_content() for m in reversed(messages) if m.role == "user"))
            return StructuredResponse(content={"answer": "第一项已核验。"})
        self.calls.append(structured_model.__name__)
        if structured_model in (PlanDraft, WorkPlanDraft):
            self.planning_answers = [m.get_text_content() for m in messages if m.role == "assistant"]
        self.inputs.append([m.get_text_content() for m in messages if m.role == "user"])
        if structured_model.__name__ == "LeaderPlan":
            return await super().generate_structured_output(messages, structured_model, **kwargs)
        return StructuredResponse(content=self.decisions.pop(0))

    async def __call__(self, messages, *, tools, **kwargs):
        if not tools and "汇总阶段" in messages[0].get_text_content():
            self.summary_input = [m.get_text_content() for m in messages]
            return text_response("已按实际回信汇总。")
        return await super().__call__(messages, tools=tools, **kwargs)


class ModeTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "modes.db"
        self.model = ModeModel()
        self.open_service()

    def open_service(self):
        self.store = StudyStore(self.path)
        tool = FunctionTool(exercise, name=EXERCISE_TOOL_NAME, is_read_only=True)
        self.service = create_study_service(self.store, {tool.name: tool}, self.model)
        self.service.start()

    async def close_service(self):
        await self.service.shutdown()
        self.store.close()

    async def asyncTearDown(self):
        await self.close_service()

    async def wait(self, status):
        async with asyncio.timeout(6):
            while True:
                session = self.service.get_session("chat")
                root = session.jobs[0]
                if root.status == status:
                    return session
                self.assertTrue(session.busy, root.last_error or root.status)
                await asyncio.sleep(.01)

    async def test_planning_labels_only_the_model_copy_of_prior_answers(self):
        self.model.decisions = [
            {"action": "direct", "answer": "当时有三个选项。"},
            {"action": "direct", "answer": "请以最新查询为准。"},
        ]
        await self.service.ask("chat", "当时有几个选项？", mode="plan")
        await self.wait("succeeded")
        await self.service.ask("chat", "这次还一样吗？", mode="plan")
        view = await self.wait("succeeded")
        history = [text for text in self.model.planning_answers if "当时有三个选项" in text]
        self.assertEqual(len(history), 1)
        self.assertIn("历史答复", history[0])
        self.assertEqual(view.messages[1].text, "当时有三个选项。")
        self.assertFalse(any("历史答复" in msg.get_text_content()
                             for msg in self.store.load("chat").context if msg.role == "assistant"))

    async def test_review_clarification_restart_and_dependency(self):
        self.model.decisions = [
            {"action": "create", "steps": [step("a", review_required=True), step("b", depends_on=["a"])]},
            {"action": "clarify", "clarification": {"question": "是否继续？"}},
            {"action": "accept"},
        ]
        first = await self.service.ask("chat", "练习", "one", "plan")
        session = await self.wait("waiting_user_input")
        self.assertEqual(session.jobs[0].plan["steps"][1]["status"], "pending")
        with self.assertRaises(SessionConflict):
            await self.service.ask("chat", "new")
        await self.close_service()
        self.open_service()
        question = self.service.get_session("chat").clarification
        reply = Answer(reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="继续")
        self.assertEqual((await self.service.answer("chat", reply)).root_job_id, first.root_job_id)
        finished = await self.wait("succeeded")
        self.assertEqual([s["status"] for s in finished.jobs[0].plan["steps"]], ["completed"] * 2)
        self.assertEqual(self.model.calls, ["PlanDraft", "Review", "Review"])
        self.assertEqual(finished.messages[-1].text, "已按实际回信汇总。")
        self.assertEqual({m.root_job_id for m in finished.messages}, {first.root_job_id})
        self.assertEqual(finished.messages[-1].answer_text, "已按实际回信汇总。")
        self.assertTrue(all(m.answer_text is None for m in finished.messages if m.role != "assistant"))

    async def test_accept_preserves_only_original_pending_steps_then_reaches_summary_once(self):
        self.model.decisions = [
            {"action": "create", "steps": [
                step("first", review_required=True), step("next", depends_on=["first"], review_required=True),
            ]},
            {"action": "accept", "remaining": [step("other", PLAN_MEMBER)]},
            {"action": "accept", "instruction": "已收到最终回信。", "remaining": []},
        ]
        task = await self.service.ask("chat", "核查后汇总", mode="plan")
        final = await self.wait("succeeded")
        self.assertEqual([(s["id"], s["status"]) for s in final.jobs[0].plan["steps"]],
                         [("first", "completed"), ("next", "completed")])
        children = self.store.children(self.store.get_job(task.root_job_id))
        self.assertEqual(sum(j.kind == "summary" for j in children), 1)
        self.assertEqual(final.jobs[0].plan["version"], 1)
        self.assertIsNone(final.pending)

    async def test_failed_review_keeps_receipt_and_does_not_dispatch_successors(self):
        self.model.decisions = [
            {"action": "create", "steps": [step("a", review_required=True), step("b", depends_on=["a"])]},
            {"action": "bad-private-model-output"},
            {"action": "bad-private-model-output"},
        ]
        task = await self.service.ask("chat", "核验结果", mode="plan")
        view = await self.wait("failed")
        self.assertIn("步骤评估", view.jobs[0].last_error)
        saved = self.store.plans.get(task.root_job_id)
        self.assertTrue(saved.steps[0].result)
        self.assertEqual(saved.steps[1].round, 0)
        events = self.service.job_events("chat", task.root_job_id)
        self.assertEqual(sum(e.kind == "report" for e in events), 1)
        self.assertTrue(any(e.kind == "model_call" and "ValidationError" in e.content for e in events))
        self.assertNotIn("bad-private-model-output", str(events))

    async def test_report_and_plan_bind_atomically_then_restart_before_review(self):
        await self.service.shutdown()
        request = self.store.enqueue_message("chat", "核查", None, "plan")
        leader = self.store.claim_job(request.job_id)
        routing = PlanRouting(self.store, leader, "Leader", {PLAN_MEMBER})
        routing.plan = Plan.create([StepSpec(**step("a", PLAN_MEMBER, review_required=True))], {PLAN_MEMBER})
        routing.ready = routing.plan.advance()
        with self.store.transaction():
            routing.commit()
            self.store.finish_job(leader, "succeeded")
        member = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        self.store.bind_input(member, self.store.load(member.actor_session_key), [member.inbox_seq])
        self.store.send_mail(member, "chat", PLAN_MEMBER, "交付证据", "report:test", final_delivery=True)
        self.store.finish_job(member, "succeeded")
        inbox = self.store.claim_job(self.store.pending_jobs()[0].job_id)
        state = self.store.load("chat")
        with patch.object(self.store, "_write_state", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.store.bind_input(inbox, state, [inbox.inbox_seq])
        self.assertEqual(self.store.plans.get(leader.root_job_id).steps[0].status, "dispatched")
        self.assertEqual(len(self.store.unread_mail(inbox)), 1)
        self.store.bind_input(inbox, state, [inbox.inbox_seq])
        self.assertEqual(self.store.plans.get(leader.root_job_id).reviewing.result, "交付证据")
        self.store.release_claims()
        self.store.close()
        self.model.decisions = [{"action": "accept"}]
        self.open_service()
        await self.wait("succeeded")
        self.assertEqual(self.model.calls, ["Review"])
        events = self.service.job_events("chat", request.root_job_id)
        self.assertEqual(sum(e.kind == "report" for e in events), 1)
        self.assertEqual(sum(e.kind == "assignment" for e in events), 1)

    async def test_summary_sees_only_previous_completed_public_dialogue(self):
        self.model.decisions = [
            {"action": "direct", "answer": "第一部分已确认"},
            {"action": "create", "steps": [step("a")]},
        ]
        await self.service.ask("chat", "核查第一部分", mode="plan")
        await self.wait("succeeded")
        await self.service.ask("chat", "结合第二部分综合分析", mode="plan")
        await self.wait("succeeded")
        summary = self.model.summary_input
        self.assertIn("核查第一部分", summary)
        self.assertIn("第一部分已确认", summary)
        self.assertIn("结合第二部分综合分析", summary)

    async def test_auto_plan_corrects_invalid_graph_before_any_delivery(self):
        await self.service.shutdown()
        tool = FunctionTool(exercise, name=EXERCISE_TOOL_NAME, is_read_only=True)
        member = MemberRegistration(exercise_agent.ROLE, lambda store, job: [tool])
        self.service = create_team_service(self.store, self.model, members=[member])
        self.service.start()
        self.model.decisions = [
            {"mode": "plan"},
            {"action": "create", "steps": [step("a", depends_on=["gone"])]},
            {"action": "create", "steps": [step("b")]},
        ]
        task = await self.service.ask("chat", "多步核验", mode="auto")
        await self.wait("succeeded")
        self.assertEqual(self.model.calls, ["ModeChoice", "WorkPlanDraft", "WorkPlanDraft"])
        events = self.service.job_events("chat", task.root_job_id)
        self.assertEqual([e.step_id for e in events if e.kind == "assignment"], ["b"])
        self.assertEqual(sum(e.kind == "report" for e in events), 1)

    async def test_silent_cutoff_repairs_only_public_draft_without_replaying_work(self):
        self.model.respond = lambda *_: text_response("第一项已核验。下一")
        self.model.check_actions = ["repair", "publish"]
        task = await self.service.ask("chat", "private input", mode="react")
        view = await self.wait("succeeded")
        self.assertEqual(self.model.checks, [["第一项已核验。下一"], ["第一项已核验。"]])
        self.assertIn("private input", self.model.evidence[0])
        self.assertNotIn("第一项已核验。下一", self.model.evidence[0])
        self.assertEqual(view.messages[-1].text, "第一项已核验。")
        self.assertEqual(view.messages[-1].answer_text, "第一项已核验。")
        self.assertEqual(view.messages[-1].root_job_id, task.root_job_id)
        self.assertEqual(self.model.calls, ["LeaderPlan"])
        events = self.service.job_events("chat", task.root_job_id)
        route, = [e for e in events if e.kind == "model_call" and e.name == "首步决策"]
        self.assertEqual(route.attributes["action"], "direct")
        self.assertNotIn("retry_of", route.attributes)
        self.assertEqual([e.content for e in events if e.kind == "text"][-1], "第一项已核验。")

    async def test_incomplete_replacement_stops_without_repeating_work(self):
        self.model.decisions = [{"action": "create", "steps": [step("a")]}]
        self.model.check_actions = ["repair", "repair"]
        task = await self.service.ask("chat", "核查", mode="plan")
        view = await self.wait("failed")
        self.assertIn("答复仍不完整", view.jobs[0].last_error)
        self.assertEqual(len(self.model.evidence), 1)
        events = self.service.job_events("chat", task.root_job_id)
        self.assertEqual(sum(e.kind == "assignment" for e in events), 1)
        self.assertEqual(sum(e.kind == "report" for e in events), 1)

    async def test_incomplete_model_output_never_becomes_success(self):
        for reason, hint in ((FinishedReason.CONTENT_FILTER, "内容过滤"), (FinishedReason.LENGTH, "长度上限")):
            with self.subTest(reason=reason):
                def cut_off(messages, tools):
                    response = text_response("未完成的输出")
                    response.finished_reason = reason
                    return response

                self.model.respond = cut_off
                job = await self.service.ask("chat", "hello", mode="react")
                view = await self.wait("failed")
                self.assertIn(hint, view.jobs[0].last_error)
                self.assertFalse(self.model.checks)
                events = self.service.job_events("chat", job.root_job_id)
                self.assertTrue(any(e.kind == "model_call" and reason.value in e.content for e in events))

    async def check_approval(self, approved):
        save = step("save", PLAN_MEMBER)
        save["instruction"] = PLAN_HANDOFF + "学习草稿"
        self.model.decisions = [{"action": "create", "steps": [save, step("next", depends_on=["save"])]}]
        task = await self.service.ask("chat", "save", "id", "plan")
        session = await self.wait("waiting_approval")
        with self.assertRaises(SessionConflict):
            await self.service.ask("chat", "new", mode="react")
        await self.close_service()
        self.open_service()
        decision = Decision(reply_id=session.pending.reply_id, approved=approved, request_id="yes")
        accepted = await self.service.decide("chat", decision)
        self.assertEqual(accepted.root_job_id, task.root_job_id)
        self.assertEqual(await self.service.decide("chat", decision), accepted)
        final = await self.wait("succeeded")
        steps = final.jobs[0].plan["steps"]
        expected = ["completed", "completed"] if approved else ["rejected", "skipped"]
        self.assertEqual([s["status"] for s in steps], expected)
        self.assertEqual(bool(self.store.latest_plan("chat")), approved)
        with self.assertRaises(JobConflict):
            await self.service.decide("chat", Decision(reply_id=decision.reply_id, approved=not approved))

    async def test_approval_after_restart(self):
        await self.check_approval(True)

    async def test_denial_after_restart(self):
        await self.check_approval(False)

    async def test_plan_commit_rollback_and_recovery_after_mode_choice(self):
        await self.service.shutdown()
        message = self.store.enqueue_message("chat", "hello", None, "auto")
        job = self.store.claim_job(message.job_id)
        self.store.choose_mode(job, "plan")
        routing = PlanRouting(self.store, job, "Leader", {PLAN_MEMBER})
        routing.plan = Plan.create([StepSpec(**step("a", PLAN_MEMBER))], {PLAN_MEMBER})
        routing.ready = routing.plan.advance()
        with patch.object(self.store, "send_mail", return_value=False):
            with self.assertRaises(JobConflict), self.store.transaction():
                routing.commit()
        self.assertIsNone(self.store.plans.get(job.root_job_id))
        self.assertFalse(self.store.pending_jobs())
        self.store.release_claims()
        self.store.recover_jobs()
        self.service = create_team_service(self.store, self.model)
        self.model.decisions = [{"action": "direct", "answer": "hello"}]
        self.service.start()
        view = await self.wait("succeeded")
        self.assertEqual(view.jobs[0].mode, "plan")
        self.assertEqual(self.model.calls, ["PlanDraft"])

    async def test_member_question_and_resume_after_user_input(self):
        def respond(messages, tools):
            results = {b.name for msg in messages for b in msg.get_content_blocks("tool_result")}
            if ASK_LEADER_TOOL in results or REPORT_TOOL in results:
                return text_response("回信已发送")
            hints = [str(b.hint) for msg in messages for b in msg.get_content_blocks("hint")]
            if any("使用最新数据" in hint for hint in hints):
                return call_tools(tool_call(REPORT_TOOL, content="已核验最新数据"))
            return call_tools(tool_call(ASK_LEADER_TOOL, question="需要核验哪一版数据？"))

        self.model.respond = respond
        self.model.decisions = [
            {"action": "create", "steps": [step("check")]},
            {"action": "clarify", "clarification": {"question": "哪一版？"}},
            {"action": "supplement", "instruction": "使用最新数据"},
        ]
        await self.service.ask("chat", "检查数据", mode="plan")
        question = (await self.wait("waiting_user_input")).clarification
        await self.service.answer("chat", Answer(
            reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="最新",
        ))
        final = await self.wait("succeeded")
        check, = final.jobs[0].plan["steps"]
        self.assertEqual((check["round"], check["status"]), (2, "completed"))

    async def test_parallel_report_is_processed_while_other_member_awaits_approval(self):
        save = step("save", PLAN_MEMBER)
        save["instruction"] = PLAN_HANDOFF + "草稿"
        self.model.decisions = [{"action": "create", "steps": [save, step("independent")]}]
        task = await self.service.ask("chat", "parallel", mode="plan")
        async with asyncio.timeout(5):
            while True:
                view = self.service.get_session("chat")
                plan = view.jobs[0].plan
                if view.pending and plan["steps"][1]["status"] == "completed":
                    break
                await asyncio.sleep(.02)
        self.assertEqual(plan["steps"][0]["status"], "waiting_approval")
        await self.service.cancel("chat", task.root_job_id)
        cancelled = await self.wait("cancelled")
        self.assertEqual(cancelled.jobs[0].plan["phase"], "interrupted")
        self.assertEqual(cancelled.jobs[0].plan["steps"][1]["status"], "completed")
        self.assertIsNone(cancelled.pending)
        with self.assertRaises(SessionConflict):
            await self.service.decide("chat", Decision(reply_id=view.pending.reply_id, approved=True))
        await self.service.ask("chat", "hello", mode="react")
        await self.wait("succeeded")

    async def test_history_is_durable_scoped_and_deduplicated(self):
        # 成员投信即收尾。让脚本在工具调用前给出一段可见正文，验证实际产生的内容只保存一次。
        def respond(messages, tools):
            response = study_response(messages, tools)
            if any(isinstance(b, ToolCallBlock) and b.name == REPORT_TOOL for b in response.content):
                response.content.insert(0, TextBlock(text="已核对练习预算。"))
            return response

        self.model.respond = respond
        self.model.decisions = [{"action": "create", "steps": [step("a")]}]
        task = await self.service.ask("chat", "first", mode="plan")
        view = await self.wait("succeeded")
        self.assertTrue(any(m.role == "member" and "练习预算" in m.text for m in view.messages))
        await self.service.ask("chat", "another")
        await self.wait("succeeded")
        await self.close_service()
        self.open_service()
        events = self.service.job_events("chat", task.root_job_id)
        self.assertIsNone(self.service.job_events("other", task.root_job_id))
        self.assertIsNone(self.service.job_events("chat", task.job_id))
        self.assertEqual(self.service.job_events("chat", task.root_job_id, events[1].seq), events[2:])
        self.assertNotIn("another", str(events))
        self.assertNotIn(MEMBER_PROMPT.split("。", 1)[0], str(events))
        results = [e for e in events if e.kind == "tool_result" and e.name == EXERCISE_TOOL_NAME]
        self.assertEqual(len(results), 1)
        self.assertIn("练习预算", results[0].content)
        self.assertEqual(len([e for e in events if e.kind == "report"]), 1)
        self.assertEqual([e.content for e in events if e.kind == "text" and e.actor == exercise_agent.ROLE.name],
                         ["已核对练习预算。"])

    async def test_mode_is_per_root(self):
        await self.service.shutdown()
        self.service = create_team_service(self.store, self.model)
        self.service.start()
        self.model.decisions = [
            {"action": "direct", "answer": "第二轮"},
            {"mode": "plan"}, {"action": "direct", "answer": "第三轮"},
        ]
        for mode in ("react", "plan", "auto"):
            result = await self.service.ask("chat", "hello", mode, mode)
            await self.wait("succeeded")
            self.assertEqual(await self.service.ask("chat", "hello", mode, mode), result)
        session = self.service.get_session("chat")
        self.assertEqual([j.mode for j in session.jobs], ["plan", "plan", "react"])
        self.assertEqual([j.requested_mode for j in session.jobs], ["auto", "plan", "react"])
        self.assertEqual([m.text for m in session.messages if m.role == "user"], ["hello"] * 3)
        self.assertEqual([m.root_job_id for m in session.messages if m.role == "user"],
                         [job.job_id for job in reversed(session.jobs)])

    async def test_cancelled_request_stays_visible_but_is_not_a_future_instruction(self):
        await self.service.shutdown()
        self.service = create_team_service(self.store, self.model)
        self.service.start()
        self.model.decisions = [
            {"action": "direct", "answer": "已完成"},
            {"action": "clarify", "clarification": {"question": "需要哪一份？"}},
            {"mode": "plan"}, {"action": "direct", "answer": "新的回答"},
        ]
        await self.service.ask("chat", "completed", mode="plan")
        await self.wait("succeeded")
        cancelled = await self.service.ask("chat", "abandoned", mode="plan")
        await self.wait("waiting_user_input")
        await self.service.cancel("chat", cancelled.root_job_id)
        await self.service.ask("chat", "latest", mode="auto")
        view = await self.wait("succeeded")
        self.assertIn("abandoned", [m.text for m in view.messages])
        self.assertEqual(self.model.inputs[-2:], [["completed", "latest"]] * 2)
