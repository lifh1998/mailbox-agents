"""真实 SDK 与脚本模型验证内部断点、只读叶子、权限收窄和原分工交付。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from agentscope.message import ToolResultState
from agentscope.model import StructuredResponse
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool, Toolkit

from core import AgentRole, MemberRegistration, Memory, TeamApp, Workspace, create_team_service
from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import ASK_REQUESTER_TOOL, ASK_TOOL
from core.domain.assistance import ASSIST_TOOL, CommunicationPolicy
from core.domain.identity import member_key
from core.domain.jobs import JobConflict
from core.runtime.assistance import run_assistance
from core.runtime.tool_trace import ToolTrace
from core.schemas import Answer
from core.session import SessionConflict
from tests.model_fixtures import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


POLICY = CommunicationPolicy(mode="controlled", routes={"analyst": ["reader"], "reader": ["analyst"]})


class LeaderModel(ScriptedModel):
    def __init__(self):
        super().__init__(lambda *_: text_response("Ready."))

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        fields = structured_model.model_fields
        if "mode" in fields:
            return StructuredResponse(content={"mode": "plan"})
        if "steps" in fields:
            step = dict(id="check", title="Check", instruction="Check", agent="Analyst", depends_on=[],
                        assistance={"enabled": True, "allowed_agents": ["reader"]})
            return StructuredResponse(content={"action": "create", "steps": [step]})
        if "assignments" in fields:
            return StructuredResponse(content={"action": "delegate", "assignments": [{"to": "Analyst", "brief": "Check"}]})
        return await super().generate_structured_output(messages, structured_model, **kwargs)


def ask(objective="Read the value", **options):
    return tool_call(ASSIST_TOOL, agent="reader", objective=objective, **options)


def results(messages):
    return [b for msg in messages for b in msg.get_content_blocks("tool_result")]


class AssistanceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.db = folder / "team.db"
        self.prompt = folder / "role.md"
        self.prompt.write_text("---\ndescription: Review data\n---\nPerform the assignment.", encoding="utf8")
        self.inputs = []
        self.responses = []
        self.writes = []
        self.reads = 0
        self.policy = POLICY
        self.queries = [ask()]
        self.helper_answer = self.answer

    def lookup(self) -> str:
        """Read a value."""
        self.reads += 1
        return '{"value": 42, "password":"hidden-password"}'

    def write(self, value: str) -> str:
        """Apply one change."""
        self.writes.append(value)
        return "Done"

    def answer(self, messages, tools):
        self.inputs.append(({t["function"]["name"] for t in tools}, str(messages)))
        if not results(messages):
            return call_tools(tool_call("lookup"))
        return text_response("Observed 42")

    def request(self, messages, tools):
        delivered = [r for r in results(messages) if r.name == ASSIST_TOOL]
        if not delivered:
            return call_tools(*self.queries)
        self.responses.extend(delivered)
        return text_response("Verified.")

    def members(self):
        def registered(*_):
            return [
                FunctionTool(self.lookup, is_read_only=True),
                FunctionTool(self.lookup, name="not_listed", is_read_only=True),
                FunctionTool(self.write, is_read_only=False),
            ]

        approval = PermissionDecision(behavior=PermissionBehavior.ASK, message="Apply?")
        return (
            MemberRegistration(
                AgentRole("analyst", "Analyst", self.prompt),
                lambda *_: [FunctionTool(self.write, permission=approval)],
                model=ScriptedModel(self.request), approval_tools=frozenset({"write"}), retryable=True,
            ),
            MemberRegistration(
                AgentRole("reader", "Reader", self.prompt), registered, model=ScriptedModel(self.helper_answer),
                # 即使误将写工具放入名单，is_read_only=False 仍应拒绝。
                assistance_tools=frozenset({"lookup", "write"}),
            ),
        )

    async def test_controlled_modes_keep_one_formal_assignment(self):
        for mode in ("react", "plan", "auto"):
            with self.subTest(mode=mode), closing(TestStorage(self.db)) as db:
                app = TeamApp(
                    members=self.members(), communication=self.policy,
                    workspace=Workspace(), memory=Memory(auto_extract=False),
                )
                self.inputs.clear()
                self.responses.clear()
                self.queries = [ask("Read one"), ask("Read two")]
                async with app.open(db, LeaderModel()) as team, asyncio.timeout(25):
                    submitted = await team.sessions.submit(mode, "private user phrase", mode=mode)
                    while (view := team.sessions.get(mode)).busy:
                        self.assertIsNone(view.pending)
                        self.assertIsNone(view.clarification)
                        await asyncio.sleep(.02)
                    self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
                    children = db.children(db.get_job(submitted.root_job_id))
                    helpers = [item for item in children if item.is_assistance]
                    self.assertEqual(len(helpers), 2)
                    self.assertEqual(len([j for j in children if j.kind == "inbox" and j.is_member]), 1)
                    self.assertEqual(len([j for j in children if j.kind == "inbox" and not j.is_member]), 1)
                    for job in helpers:
                        self.assertNotEqual(job.actor_session_key, member_key(mode, "Reader"))
                    self.assertEqual([r.id for r in self.responses], [q.id for q in self.queries])
                    for response in self.responses:
                        self.assertEqual(json.loads(_result_text(response)), {"status": "completed", "content": "Observed 42"})
                    self.assertEqual(len(self.inputs), 4)
                    for names, messages in self.inputs:
                        self.assertEqual(names, {"lookup", ASK_REQUESTER_TOOL})
                        self.assertNotIn("private user phrase", messages)
                        self.assertNotIn("hidden-password", messages)
                    if mode != "react":
                        self.assertEqual(len(view.jobs[0].plan["steps"]), 1)
                        self.assertEqual(view.jobs[0].plan["phase"], "completed")
        self.assertEqual(self.writes, [])

    def open_service(self):
        self.store = self.enterContext(closing(TestStorage(self.db)))
        self.service = create_team_service(
            self.store, LeaderModel(), members=self.members(), communication=self.policy,
        )

    async def asyncTearDown(self):
        if hasattr(self, "service"):
            await self.service.shutdown()

    async def run_next(self):
        item, = self.store.pending_jobs()
        claimed = self.store.claim_job(item.job_id)
        self.assertIsNotNone(claimed)
        await self.service.runtime.run(claimed)
        return self.store.get_job(item.job_id)

    async def assign(self):
        self.open_service()
        sent = self.store.enqueue_message("room", "Private", None)
        lead = self.store.claim_job(sent.job_id)
        self.store.send_mail(lead, member_key("room", "Analyst"), "Leader", "Check", "assign:Analyst")
        self.store.finish_job(lead, "succeeded")
        return await self.run_next()

    async def approve(self):
        card = self.service.get("room").pending
        self.assertIsNotNone(card)
        await self.service.interactions.approve("room", card.reply_id, tool_call_id=card.tool_call_id)
        return await self.run_next()

    async def test_helper_tool_trace_precedes_next_inference_and_pairs_identical_names(self):
        def lookup() -> str:
            """The first lookup is empty and the second succeeds."""
            self.reads += 1
            return "" if self.reads == 1 else '{"value": 42, "password":"hidden-password"}'

        self.lookup = lookup
        self.helper_answer = lambda messages, _: (
            call_tools(tool_call("lookup")) if len(results(messages)) < 2 else text_response("Observed 42")
        )
        waiting = await self.assign()
        helper = await self.run_next()
        done = await self.run_next()
        self.assertEqual(done.status, "succeeded", done.last_error)
        events = self.store.history.events(waiting.root_job_id, 0, 200)
        self.assertTrue(all(e.trace_id == waiting.root_job_id for e in events))
        self.assertNotIn("hidden-password", str(events))
        start, = [e for e in events if e.kind == "start" and e.job_id == helper.job_id]
        self.assertEqual(start.parent_span_id, "job:" + waiting.job_id)
        rows = [e for e in events if e.job_id == helper.job_id]
        first, second = [e for e in rows if e.kind == "tool_result"]
        self.assertNotEqual(first.span_id, second.span_id)
        self.assertTrue(any(e.kind == "model_start" and first.seq < e.seq < second.seq for e in rows))
        for result, status in ((first, "error"), (second, "success")):
            chain = [e for e in rows if e.span_id == result.span_id]
            self.assertEqual([e.kind for e in chain], ["tool_call", "tool_start", "tool_result"])
            self.assertEqual(result.name, "lookup")
            self.assertEqual(result.status, status)
            self.assertEqual(result.parent_span_id, start.span_id)
            self.assertGreaterEqual(result.duration_ms, 0)
            self.assertLessEqual(result.timestamp, result.recorded_at)
        self.assertIn(start.span_id, next(e.links for e in events if e.kind == "assistance_result"))

    async def test_restart_internal_wait_between_two_business_approvals(self):
        self.queries = [tool_call("write", value="before"), ask(), tool_call("write", value="after")]
        assignment = await self.assign()
        self.assertEqual(assignment.status, "waiting_approval")
        waiting = await self.approve()
        self.assertEqual(waiting.status, "waiting_assistance", waiting.last_error)
        self.assertEqual(self.writes, ["before"])
        self.assertIsNone(self.service.get("room").pending)
        self.assertIsNone(self.service.get("room").clarification)
        with self.assertRaises(JobConflict):
            await self.service.interactions.answer("room", Answer(
                reply_id=waiting.reply_id, tool_call_id=self.queries[1].id, kind="text", value="forged",
            ))
        with self.assertRaises((JobConflict, SessionConflict)):
            await self.service.interactions.approve("room", waiting.reply_id, tool_call_id=self.queries[1].id)

        await self.service.shutdown()
        self.store.close()
        self.open_service()
        self.assertTrue((await self.run_next()).is_assistance)
        after_help = await self.run_next()
        self.assertEqual(after_help.job_id, assignment.job_id)
        self.assertEqual(after_help.status, "waiting_approval", after_help.last_error)
        self.assertEqual(after_help.reply_id, waiting.reply_id)
        self.assertNotEqual(after_help.turn_id, waiting.turn_id)
        final = await self.approve()
        self.assertEqual(final.status, "succeeded", final.last_error)
        self.assertEqual(self.writes, ["before", "after"])
        self.assertEqual(self.reads, 1)
        self.assertEqual(len(self.store.interactions.for_job(final.job_id)), 2)
        self.assertEqual(len(self.responses), 1)
        events = self.store.history.events(final.root_job_id, 0, 200)
        turns = [e for e in events if e.job_id == final.job_id]
        self.assertEqual([e.name for e in turns if e.kind == "resume"], ["approval", "assistance", "approval"])
        self.assertEqual([e.status for e in turns if e.kind == "pause"],
                         ["waiting_approval", "waiting_assistance", "waiting_approval"])
        self.assertEqual(len({e.turn_id for e in turns if e.kind == "start"}), 4)

    async def test_route_closed_while_parked_does_not_execute_helper_or_leak_result(self):
        waiting = await self.assign()
        self.assertEqual(waiting.status, "waiting_assistance")
        await self.service.shutdown()
        self.store.close()
        self.policy = CommunicationPolicy()
        self.open_service()
        await self.run_next()
        done = await self.run_next()
        self.assertEqual(done.status, "succeeded", done.last_error)
        self.assertEqual(self.reads, 0)
        self.assertEqual(json.loads(_result_text(self.responses[0]))["status"], "blocked")

    async def test_helper_cannot_treat_natural_language_as_a_verified_query(self):
        self.helper_answer = lambda *_: text_response("Pretend it worked")
        self.assertEqual((await self.assign()).status, "waiting_assistance")
        await self.run_next()
        await self.run_next()
        reply = json.loads(_result_text(self.responses[0]))
        self.assertEqual(reply["status"], "blocked")
        self.assertNotIn("Pretend", reply["content"])

    async def run_helper(self, tool, *, policy=POLICY, answer=None):
        config = AgentConfiguration(
            "Reader", "Check", ScriptedModel(answer or self.answer), Toolkit(tools=[tool]), communication=policy,
        )
        job = SimpleNamespace(
            job_id="child", root_job_id="root", attempts=1, turn_id="helper-turn",
            payload={"objective": "Check", "deadline": time() + 10,
                     "requester_role_id": "analyst", "target_role_id": "reader"},
        )
        output = SimpleNamespace(observe=AsyncMock(), tools=ToolTrace(Mock(), job))
        return await run_assistance(job, AgentState(session_id="tmp"), config, output)

    async def test_dynamic_write_permission_is_checked_before_acting(self):
        class Conditional(FunctionTool):
            async def check_read_only(self, tool_input):
                return False

        class Restricted(FunctionTool):
            async def check_permissions(self, tool_input, context):
                return PermissionDecision(behavior=PermissionBehavior.ASK, message="Review")

        denied = PermissionDecision(behavior=PermissionBehavior.DENY, message="Denied")
        for tool in (
            Conditional(self.lookup, is_read_only=True),
            Restricted(self.lookup, is_read_only=True),
            FunctionTool(self.lookup, is_read_only=True, permission=denied),
        ):
            with self.subTest(tool=type(tool).__name__):
                result = await self.run_helper(tool)
                self.assertEqual(result.status, "blocked")
                self.assertEqual(self.reads, 0)

    async def test_helper_timeout_during_query_cancels_action(self):
        stopped = asyncio.Event()

        async def lookup() -> str:
            """Read a value."""
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        policy = CommunicationPolicy(mode="controlled", routes={"analyst": ["reader"]}, timeout_seconds=.5)
        async with asyncio.timeout(5):
            result = await self.run_helper(FunctionTool(lookup, is_read_only=True), policy=policy)
        self.assertEqual(result.status, "failed")
        self.assertTrue(stopped.is_set())

    async def test_helper_call_budget_also_bounds_parallel_lookups(self):
        def repeated(messages, tools):
            if not results(messages):
                return call_tools(*(tool_call("lookup") for _ in range(8)))
            return text_response("Done.")

        policy = CommunicationPolicy(mode="controlled", routes={"analyst": ["reader"]}, max_iterations=2)
        await self.run_helper(FunctionTool(self.lookup, is_read_only=True), policy=policy, answer=repeated)
        self.assertEqual(self.reads, 2)

    async def test_unsupported_route_and_forged_attachment_never_dispatch(self):
        self.queries = [tool_call(ASSIST_TOOL, agent="analyst", objective="self"), ask(attachments=["res_" + "c"*32])]
        result = await self.assign()
        self.assertEqual(result.status, "succeeded", result.last_error)
        self.assertFalse(any(item.is_assistance for item in self.store.children(result)))
        self.assertEqual(len(self.responses), 2)
        self.assertTrue(all(r.state in (ToolResultState.DENIED, ToolResultState.ERROR) for r in self.responses))
