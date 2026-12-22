"""协助方只能向本次申请人提问，提问结束本次协助，不能伪装为只读依据。"""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from agentscope.state import AgentState
from agentscope.tool import FunctionTool

from core import AgentRole, MemberRegistration, create_team_service
from core.domain.assistance import ASK_REQUESTER_TOOL, ASSIST_TOOL, CommunicationPolicy
from core.domain.identity import member_key
from core.domain.plan import Plan, StepSpec
from core.runtime.assistance import run_assistance
from core.runtime.events import TurnEvents
from tests.model_fixtures import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class AskRequesterTests(IsolatedAsyncioTestCase):
    policy = CommunicationPolicy(mode="controlled", routes={"analyst": ["reader"]})

    def setUp(self):
        prompt = Path(self.enterContext(TemporaryDirectory())) / "reader.md"
        prompt.write_text("---\ndescription: Read data.\n---\nRead data.", encoding="utf8")
        self.role = AgentRole("reader", "Reader", prompt)
        self.reads = 0
        self.store = Mock(spec=["record_trace"])
        self.bus = AsyncMock()
        self.job = SimpleNamespace(
            job_id="child", root_job_id="root", attempts=1, turn_id="turn", kind="assistance",
            actor_session_key="tmp", payload={"objective": "Check", "deadline": time() + 20,
                                             "requester_role_id": "analyst", "target_role_id": "reader"},
        )

    def lookup(self) -> str:
        """Read data."""
        self.reads += 1
        return "Observed 42"

    async def run_helper(self, *calls, allowed=True):
        reader = MemberRegistration(
            self.role, lambda *_: [FunctionTool(self.lookup, is_read_only=True)],
            assistance_tools=frozenset({"lookup"}) if allowed else frozenset(),
        )
        self.respond = Mock(side_effect=[call_tools(*calls), text_response("Assumed success")])
        config = reader.configure_assistance(self.store, self.job, ScriptedModel(self.respond), self.policy)
        available = {t["function"]["name"] for t in await config.toolkit.get_tool_schemas()}
        self.assertEqual(available, {"lookup", ASK_REQUESTER_TOOL} if allowed else set())
        state = AgentState(session_id="tmp")
        output = TurnEvents(self.job, self.store, self.bus, dict)
        return await run_assistance(self.job, state, config, output)

    async def test_question_finishes_without_new_model_calls_or_approval(self):
        result = await self.run_helper(tool_call(ASK_REQUESTER_TOOL, question="  Which unit? token=secret-value  "))
        self.assertEqual(result.status, "need_information")
        self.assertTrue(result.content.startswith("Which unit?"))
        self.assertNotIn("secret-value", result.content)
        self.assertEqual(self.reads, 0)
        self.respond.assert_called_once()
        self.assertFalse(any(c.args[0] in {"clarification", "approval"} for c in self.bus.emit.await_args_list))
        events = [
            c.args[1] for c in self.store.record_trace.call_args_list if c.kwargs.get("name") == ASK_REQUESTER_TOOL
        ]
        self.assertEqual(events, ["tool_call", "tool_start", "tool_result"])

    async def test_invalid_question_and_mixed_batch_do_not_issue_queries(self):
        def ask(**args):
            return tool_call(ASK_REQUESTER_TOOL, **args)

        for batch in (
            [ask(question="   ")],
            [ask(question="Which unit?", agent="leader")],
            [ask(question="Which unit?", attachments=[])],
            [ask(question="Which unit?", progress="private")],
            [ask(question="Which unit?"), tool_call("lookup")],
            [tool_call("lookup"), ask(question="Which unit?")],
            [ask(question="Which unit?"), ask(question="Which source?")],
        ):
            with self.subTest(batch=batch):
                result = await self.run_helper(*batch)
                self.assertEqual(result.status, "blocked")
                self.assertEqual(self.reads, 0)
                self.respond.assert_called_once()

    async def test_no_query_permission_also_means_no_question(self):
        result = await self.run_helper(tool_call(ASK_REQUESTER_TOOL, question="Which unit?"), allowed=False)
        self.assertEqual(result.status, "blocked")
        self.respond.assert_not_called()

    def test_business_tool_cannot_shadow_question(self):
        for name in (ASK_REQUESTER_TOOL, "ask_leader", "report_to_leader", "report_to_requester"):
            tool = FunctionTool(self.lookup, name=name, is_read_only=True)
            reader = MemberRegistration(self.role, lambda *_: [tool], assistance_tools=frozenset({name}))
            with self.assertRaises(ValueError):
                reader.configure_assistance(self.store, self.job, Mock(), self.policy)

    async def test_plan_question_resumes_requester_after_restart_and_returns_one_report(self):
        calls = [tool_call(ASSIST_TOOL, agent="reader", objective=goal) for goal in ("Read", "Read unit 4")]
        answers = []

        def analyze(messages, tools):
            names = {item["function"]["name"] for item in tools}
            self.assertIn(ASK_REQUESTER_TOOL, names)
            self.assertFalse({"ask_user", "ask_leader", "report_to_leader", "report_to_requester"} & names)
            replies = [b for m in messages for b in m.get_content_blocks("tool_result") if b.name == ASSIST_TOOL]
            if replies:
                answers.append((replies[-1].id, json.loads(_result_text(replies[-1]))))
            if len(answers) < 2:
                return call_tools(calls[len(answers)])
            return text_response("Verified 42")

        def read(messages, tools):
            self.assertEqual({item["function"]["name"] for item in tools}, {"lookup", ASK_REQUESTER_TOOL})
            if "Read unit 4" not in str(messages):
                return call_tools(tool_call(ASK_REQUESTER_TOOL, question="Which unit?"))
            if not any(m.get_content_blocks("tool_result") for m in messages):
                return call_tools(tool_call("lookup"))
            return text_response("Observed 42")

        members = (
            MemberRegistration(AgentRole("analyst", "Analyst", self.role.prompt_path), lambda *_: (),
                               model=ScriptedModel(analyze), retryable=True),
            MemberRegistration(self.role, lambda *_: [FunctionTool(self.lookup, is_read_only=True)],
                               model=ScriptedModel(read), assistance_tools=frozenset({"lookup"})),
        )
        path = self.role.prompt_path.with_name("test.db")

        def service_for(db):
            return create_team_service(db, ScriptedModel(lambda *_: self.fail("Unexpected Leader inference")),
                                       members=members, communication=self.policy)

        async def execute(db, service):
            item, = db.pending_jobs()
            await service.runtime.run(db.claim_job(item.job_id))
            self.assertIsNone(service.get("room").clarification)
            self.assertIsNone(service.get("room").pending)
            return db.get_job(item.job_id)

        with closing(TestStorage(path)) as db:
            service = service_for(db)
            try:
                first = db.enqueue_message("room", "Review", None, "plan")
                lead = db.claim_job(first.job_id)
                plan = Plan.create([
                    StepSpec(id="check", title="Check", agent="Analyst", instruction="Review unit 4",
                             assistance={"enabled": True, "allowed_agents": ["reader"]}),
                ], {"Analyst", "Reader"}, assistance_routes={"Analyst": frozenset({"reader"})})
                step, = plan.advance()
                db.save_execution_plan(lead, plan, "Leader")
                db.send_mail(lead, member_key("room", step.agent), "Leader", step.instruction,
                             step.delivery_key, step_id=step.id)
                db.finish_job(lead, "succeeded")
                job = await execute(db, service)
                self.assertEqual(job.status, "waiting_assistance", job.last_error)
                self.assertTrue((await execute(db, service)).is_assistance)
                pending, = db.pending_jobs()
                self.assertEqual(pending.job_id, job.job_id)
                self.assertEqual(db.assistance_result(pending)[1].status, "need_information")
                self.assertEqual(db.plans.get(job.root_job_id).steps[0].status, "dispatched")
                self.assertEqual(self.reads, 0)
            finally:
                await service.shutdown()

        with closing(TestStorage(path)) as db:
            service = service_for(db)
            try:
                self.assertEqual((await execute(db, service)).status, "waiting_assistance")
                self.assertTrue((await execute(db, service)).is_assistance)
                finished = await execute(db, service)
                self.assertEqual(finished.job_id, job.job_id)
                self.assertEqual(finished.status, "succeeded", finished.last_error)
                self.assertEqual(answers, [
                    (calls[0].id, {"status": "need_information", "content": "Which unit?"}),
                    (calls[1].id, {"status": "completed", "content": "Observed 42"}),
                ])
                self.assertEqual(self.reads, 1)
                report, = db.pending_jobs()
                self.assertFalse(report.is_member)
                self.assertEqual(report.payload["source_job_id"], job.job_id)
            finally:
                await service.shutdown()
