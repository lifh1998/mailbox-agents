"""检查专家与 Leader 间的显式结果转交。全程使用临时库和本地结果目录。"""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from agentscope.state import AgentState
from agentscope.tool import FunctionTool
from pydantic import ValidationError

from core import AgentRole, MemberRegistration, TeamApp
from core.agents.mailbox import ASK_REQUESTER_TOOL, ASK_TOOL, MemberMailbox, mailbox_tools
from core.agents.mailbox.tools import attachment_options
from core.agents.mailbox.turn import DeliveryError
from core.agents.tools.results import RESULT_TOOLS
from core.domain.artifacts import ArtifactError
from core.domain.coordination import DelegationPolicy, ExecutionContext
from core.domain.operations import BatchPolicy
from core.domain.plan import Plan, PlanError, StepSpec
from core.team.strategies.plan import PlanDraft, PlanRouting, Review, WorkPlanDraft, _ReadingPlan
from core.team.strategies.react import Assignment, LeaderRouting
from tests.model_fixtures import _result_text, call_tools, text_response, tool_call
from tests.test_modes import ModeModel
from tests.support.postgres import TestStorage

FIRST = "res_" + "a" * 32
SECOND = "res_" + "b" * 32


def step(key, **kwargs):
    return StepSpec(id=key, title=key, agent=key, instruction="Review", **kwargs)


class AttachmentScopeTests(TestCase):
    def test_plan_can_only_request_registered_read_only_actions_with_known_arguments(self):
        args = {"result_id": FIRST}
        for schema in (PlanDraft, WorkPlanDraft, Review):
            with self.assertRaises(ValidationError):
                schema(action="read_result", arguments=args)
        with self.assertRaises(ValidationError):
            _ReadingPlan(action="publish", arguments=args)
        with self.assertRaises(ValidationError):
            _ReadingPlan(action="read_result", arguments={**args, "filename": "orders"})
        request = _ReadingPlan(action="query_result", arguments=args)
        with self.assertRaises(PlanError):
            request.arguments.call(request.action, {"read_result"})
        reading = _ReadingPlan(action="read_result", arguments={**args, "metrics": [{"function": "count"}]})
        with self.assertRaises(PlanError):
            reading.arguments.call(reading.action, set(RESULT_TOOLS))

    def test_different_snapshots_are_independent_queries(self):
        first = Assignment(to="Analyst", brief="Count", attachments=[FIRST])
        second = Assignment(to="Analyst", brief="Count", attachments=[SECOND])
        unique = LeaderRouting._distinct([first, second, first], ExecutionContext(()))
        self.assertEqual([item.assignment_no for item in unique], [1, 2])
        self.assertEqual(DelegationPolicy.query_key("Count", [FIRST, SECOND]),
                         DelegationPolicy.query_key("Count", [SECOND, FIRST]))
        self.assertEqual(DelegationPolicy.query_key("Count", []), DelegationPolicy.query_key("Count"))
        for ids in ([FIRST, FIRST], ["not-a-result"]):
            with self.assertRaises(ValidationError):
                Assignment(to="Analyst", brief="Count", attachments=ids)

    def test_attachments_never_move_to_another_scope_during_grouping(self):
        work = [
            Assignment(to="Editor", brief="A", target={"id": 1}, attachments=[FIRST]),
            Assignment(to="Editor", brief="B", target={"id": 2}),
        ]
        self.assertEqual(BatchPolicy(frozenset({"Editor"})).combine({"Editor"}, work), [])
        conflict = work[0].model_copy(update={"attachments": [SECOND]})
        with self.assertRaises(DeliveryError):
            LeaderRouting._distinct([work[0], conflict], ExecutionContext(()))
        self.assertEqual(attachment_options([]), {})
        self.assertEqual(attachment_options(None), {})

    def test_supplement_preserves_or_replaces_the_original_selection(self):
        plan = Plan.create([step("Source", attachments=[FIRST])], {"Source"})
        plan.advance()
        plan.receive("Source", "question", "Which list?")
        plan.supplement("Use the same list")
        current, = plan.advance()
        self.assertEqual(plan.assignment_attachments(current), [FIRST])
        plan.receive("Source", "question", "More?")
        plan.supplement("Use the other list", attachments=[SECOND])
        current, = plan.advance()
        self.assertEqual(plan.assignment_attachments(current), [SECOND])

    def test_only_direct_completed_predecessors_can_supply_attachments(self):
        roles = {"Source", "Reader"}
        for refs in (["Source", "Source"], ["Other"]):
            with self.assertRaises(PlanError):
                Plan.create([step("Source"), step("Reader", depends_on=["Source"], attachment_steps=refs)], roles)
        plan = Plan.create([
            step("Source"), step("Reader", attachments=[FIRST], depends_on=["Source"], attachment_steps=["Source"]),
        ], roles)
        with self.assertRaises(PlanError):
            plan.assignment_attachments(plan.steps[1])
        plan.advance()
        plan.receive("Source", "completed", "Ready", attachments=[FIRST, SECOND])
        ready, = plan.advance()
        self.assertEqual(plan.assignment_attachments(ready), [FIRST, SECOND])


class MailAttachmentTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "mail.db"
        self.store = self.open_store()
        self.bus = AsyncMock()

    def open_store(self):
        store = TestStorage(self.path)
        self.addCleanup(store.close)
        return store

    def receive(self, job):
        seq, message = self.store.unread_mail(job)[0]
        state = AgentState(session_id=job.actor_session_key)
        state.append_context(job.member_name or "Leader", [message])
        self.store.bind_input(job, state, [seq])
        return message.hint

    def claim(self):
        next_job = self.store.pending_jobs()[0]
        job = self.store.claim_job(next_job.job_id)
        self.assertIsNotNone(job)
        return job

    def expert(self, name, tools=()):
        path = self.path.with_name(name + ".md")
        path.write_text(f"---\ndescription: {name}\n---\nRole {name}", encoding="utf-8")
        return MemberRegistration(AgentRole(name.lower(), name, path), lambda *_: tools)

    def test_builtin_result_tool_names_are_reserved(self):
        def inspect() -> str:
            """Inspect the current document."""
            return "ok"

        for name in RESULT_TOOLS:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "内置工具名"):
                self.expert("Source", [FunctionTool(inspect, name=name)]).configure(
                    self.store, None, self.bus, "Leader", ModeModel(),
                )

    async def run_with_attached_result(self, mode):
        """真实工具返回大结果，模型在最终正文指定附件，运行时随回信交付。"""
        captured = {}

        def lookup() -> str:
            """List task delays."""
            return json.dumps([{"delay": n} for n in range(6000)])

        def respond(messages, tools):
            names = {t["function"]["name"] for t in tools}
            outputs = {b.name: b for m in messages for b in m.get_content_blocks("tool_result")}
            prompt = messages[0].get_text_content()
            if "lookup" in names:
                if "lookup" not in outputs:
                    captured["before"] = names & RESULT_TOOLS
                    return call_tools(tool_call("lookup"))
                result_id = json.loads(_result_text(outputs["lookup"]))["result_id"]
                captured["result"] = result_id
                return text_response(json.dumps({
                    "content": "Fetched", "status": "completed", "attachments": [result_id],
                }))
            if ASK_TOOL in names and "result" not in captured:
                return call_tools(tool_call(ASK_TOOL, to="Source", brief="Inspect all delays."))
            if "Role Observer" in prompt:
                captured["observer"] = (names & RESULT_TOOLS, captured["result"] in prompt)
                return text_response("Observed")
            actor = "analyst" if ASK_REQUESTER_TOOL in names else "leader"
            captured[actor] = (names & RESULT_TOOLS, captured["result"] in prompt)
            if mode == "plan" and actor == "leader":
                captured["summary_tools"] = names
            if "query_result" not in outputs:
                return call_tools(tool_call("query_result", result_id=captured["result"],
                                            order_by="delay", descending=True, limit=1))
            result = json.loads(_result_text(outputs["query_result"]))
            captured["max"] = result["rows"][0]["delay"]
            if actor == "leader":
                return text_response("The maximum delay is 5999.")
            return text_response("Maximum delay 5999")

        model = ModeModel()
        model.respond = respond
        model.decisions = [{"action": "create", "steps": [
            step("Source").model_dump(),
            step("Analyst", depends_on=["Source"], attachment_steps=["Source"]).model_dump(),
            step("Observer", depends_on=["Source"]).model_dump(),
        ]}]
        app = TeamApp(members=(
            self.expert("Source", [FunctionTool(lookup, is_read_only=True)]),
            self.expert("Analyst"), self.expert("Observer"),
        ))
        async with app.open(self.store, model) as team, asyncio.timeout(12):
            await team.sessions.submit("docs", "Find the maximum delay.", mode=mode)
            while (view := team.sessions.get("docs")).busy:
                await asyncio.sleep(.01)
            self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
        self.assertEqual(captured["before"], set())
        self.assertEqual(captured["max"], 5999)
        return captured

    async def test_react_leader_can_query_new_result_on_receipt(self):
        seen = await self.run_with_attached_result("react")
        self.assertEqual(seen["leader"], (RESULT_TOOLS, True))

    async def test_plan_dependency_without_explicit_forward_has_no_read_access(self):
        seen = await self.run_with_attached_result("plan")
        self.assertEqual(seen["analyst"], (RESULT_TOOLS, True))
        self.assertEqual(seen["observer"], (set(), False))
        self.assertEqual(seen["leader"], (RESULT_TOOLS, True))
        self.assertEqual(seen["summary_tools"], RESULT_TOOLS)

    async def test_plan_reads_before_planning_and_at_review_without_repeating_a_step(self):
        self.store.enqueue_message("docs", "Collect", "start")
        owner = self.claim()
        item = await self.store.artifacts.save(owner, "reply", "call", "lookup", '[{"n":2},{"n":5}]')
        self.store.finish_job(owner, "succeeded")

        model = ModeModel()
        model.decisions = [
            {"action": "query_result", "arguments": {"result_id": item.result_id,
                                                     "metrics": [{"function": "max", "field": "n"}]}},
            {"action": "create", "steps": [step("Analyst", review_required=True).model_dump()]},
            {"action": "read_result", "arguments": {"result_id": item.result_id, "offset": 1}},
            {"action": "accept"},
        ]

        def respond(messages, tools):
            if any(t["function"]["name"] == ASK_REQUESTER_TOOL for t in tools):
                return text_response("Checked")
            self.assertEqual({t["function"]["name"] for t in tools}, RESULT_TOOLS)
            return text_response("Done")

        model.respond = respond
        async with TeamApp(members=(self.expert("Analyst"),)).open(self.store, model) as team, asyncio.timeout(10):
            request = await team.sessions.submit("docs", "Review the maximum", mode="plan")
            while (view := team.sessions.get("docs")).busy:
                await asyncio.sleep(.01)
            self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
            self.assertEqual(model.calls, ["PlanDraft", "PlanDraft", "Review", "Review"])
            self.assertFalse(model.decisions)
            events = team.tasks.history("docs", request.root_job_id)
            self.assertEqual(sum(e.kind == "assignment" for e in events), 1)
            self.assertEqual([e.name for e in events if e.kind == "tool_call" and e.name in RESULT_TOOLS],
                             ["query_result", "read_result"])
            pages = {e.name: json.loads(e.content.partition("\n")[2])["rows"]
                     for e in events if e.kind == "tool_result" and e.name in RESULT_TOOLS}
            self.assertEqual(pages, {"query_result": [{"max_n": 5}], "read_result": [{"n": 5}]})

    async def test_plan_forwards_only_selected_attachments_after_restart(self):
        roles = {"Source", "Analyst", "Observer"}
        first = self.store.enqueue_message("docs", "Review source", "one", "plan")
        leader = self.store.claim_job(first.job_id)
        routing = PlanRouting(self.store, leader, "Leader", roles)
        routing.plan = Plan.create([
            step("Source"),
            step("Analyst", depends_on=["Source"], attachment_steps=["Source"]),
            step("Observer", depends_on=["Source"]),
        ], roles)
        routing.ready = routing.plan.advance()
        with self.store.transaction():
            routing.commit()
            self.store.finish_job(leader, "succeeded")

        source = self.claim()
        self.receive(source)
        result = await self.store.artifacts.save(source, "r", "c", "lookup", "data")
        mailbox = MemberMailbox(self.store, self.bus, source, "Leader", "Source")
        # 交付文本不能改变收件方，也不能夹带无效附件。失败不能占用这份分工的投递键。
        for forged in ({"to": "Observer"}, {"attachments": ["bad-id"]}):
            with self.subTest(forged=forged), self.assertRaises(ValueError):
                await mailbox.report_to_requester(json.dumps({"content": "Forged", **forged}))
            self.assertFalse(self.store.has_delivery(source, mailbox.delivery_key))
        await mailbox.report_to_requester(json.dumps({
            "content": "Finished", "status": "completed", "attachments": [result.result_id],
        }))
        self.store.finish_job(source, "succeeded")

        incoming = self.claim()
        self.assertIn(result.result_id, self.receive(incoming))
        self.store.release_claims()
        self.store.close()
        self.store = self.open_store()
        self.store.recover_jobs()
        resumed = self.claim()
        self.assertEqual(resumed.job_id, incoming.job_id)
        routing = PlanRouting(self.store, resumed, "Leader", roles)
        routing.plan = self.store.plans.get(first.root_job_id)
        self.assertEqual(routing.plan.steps[0].result, "Finished")
        routing.ready = routing.plan.advance()
        with self.store.transaction():
            routing.commit()
            self.store.finish_job(resumed, "succeeded")

        for _ in range(2):
            worker = self.claim()
            with self.assertRaises(ArtifactError):
                self.store.artifacts.get(worker, result.result_id)
            text = self.receive(worker)
            self.assertIn("Finished", text)
            if worker.member_name == "Analyst":
                self.assertIn(result.result_id, text)
                self.assertEqual(self.store.artifacts.read(worker, result.result_id), "data")
            else:
                self.assertEqual(worker.member_name, "Observer")
                self.assertNotIn(result.result_id, text)
                with self.assertRaises(ArtifactError):
                    self.store.artifacts.get(worker, result.result_id)

    async def test_react_follow_up_can_share_and_replay_the_same_snapshot(self):
        self.store.enqueue_message("docs", "Collect", "one")
        leader = self.claim()
        assign, = mailbox_tools(self.store, self.bus, leader, "Leader", ["Source"])
        await assign.call(to="Source", brief="Collect")
        self.store.finish_job(leader, "succeeded")
        source = self.claim()
        self.receive(source)
        artifact = await self.store.artifacts.save(source, "r", "c", "collect", "source")
        question, = MemberMailbox(self.store, self.bus, source, "Leader", "Source").tools()
        self.assertEqual(question.name, ASK_REQUESTER_TOOL)
        await question.call(question="Who can read this?", attachments=[artifact.result_id])
        self.store.finish_job(source, "succeeded")
        reply = self.claim()
        self.receive(reply)
        self.store.finish_job(reply, "succeeded")

        self.store.enqueue_message("docs", "Ask Analyst", "two")
        leader = self.claim()
        assign, = mailbox_tools(self.store, self.bus, leader, "Leader", ["Analyst"])
        for _ in range(2):
            await assign.call(to="Analyst", brief="Review", attachments=[artifact.result_id])
        # 每次成功投递仍推送一条收发动态。重复委派不重发。
        self.assertEqual(
            [(event.args[0], event.args[1]["to"]) for event in self.bus.emit.await_args_list],
            [("mail", "Source"), ("mail", "Leader"), ("mail", "Analyst")],
        )
        analyst, = self.store.pending_jobs()
        self.assertEqual(analyst.payload["attachments"], [artifact.result_id])
        self.store.finish_job(leader, "succeeded")
        reader = self.claim()
        self.receive(reader)
        self.assertEqual(self.store.artifacts.read(reader, artifact.result_id), "source")
