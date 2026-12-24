"""步骤独立授权。覆盖创建、整图重排、旧快照与同角色连续两步。"""

import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from agentscope.model import StructuredResponse
from agentscope.tool import FunctionTool
from pydantic import ValidationError

from core import AgentRole, CommunicationPolicy, MemberRegistration, TeamApp
from core.contracts.sessions import Answer
from core.features.assistance.models import ASK_REQUESTER_TOOL, ASSIST_TOOL, StepAssistance
from core.features.mailbox.operations import BatchPolicy
from core.features.orchestration.models import Plan, PlanError, StepSpec
from tests.support.model import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage

ROUTES = {"Analyst": frozenset({"reader"})}
TEAM = {"Analyst", "Reader"}
GRANT = StepAssistance(enabled=True, allowed_agents=["reader"])


def step(key, **options):
    return StepSpec(id=key, title=key, instruction="Check", agent="Analyst", **options)


class PlanGrantTests(TestCase):
    def test_dependencies_release_only_ready_steps_and_reject_cycles(self):
        with self.assertRaises(PlanError):
            Plan.create([step("a", depends_on=["b"]), step("b", depends_on=["a"])], TEAM)
        plan = Plan.create([step("a"), step("b"), step("c", depends_on=["a"]),
                            step("d", depends_on=["b", "c"])], TEAM)
        self.assertCountEqual([item.id for item in plan.advance()], ["a", "b"])
        plan.receive("a", "completed", "A done")
        self.assertEqual([item.id for item in plan.advance()], ["c"])
        plan.receive("b", "rejected", "User denied")
        plan.receive("c", "completed", "C done")
        self.assertEqual(plan.advance(), [])
        self.assertEqual(plan.steps[-1].status, "skipped")
        self.assertEqual(plan.phase, "summarizing")

    def test_default_closed_and_strict_scope(self):
        legacy = Plan.model_validate_json(
            '{"steps":[{"id":"s","title":"test","instruction":"check","agent":"Analyst"}]}'
        )
        self.assertFalse(legacy.steps[0].assistance.enabled)
        for args in ({"enabled": True}, {"enabled": "true", "allowed_agents": ["reader"]},
                     {"enabled": False, "allowed_agents": ["reader"]},
                     {"enabled": True, "allowed_agents": ["reader", "reader"]},
                     {"enabled": True, "allowed_agents": ["reader"], "write": True}):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                StepAssistance(**args)
        for role in ("unknown", "analyst", "leader", "Reader"):
            with self.subTest(role=role), self.assertRaises(PlanError):
                Plan.create([step("s", assistance={"enabled": True, "allowed_agents": [role]})],
                            TEAM, assistance_routes=ROUTES)
        with self.assertRaises(PlanError):
            Plan.create([step("s", assistance=GRANT)], TEAM)

    def test_supplement_reuses_original_grant_and_replan_validates_only_new_steps(self):
        plan = Plan.create([step("a", assistance=GRANT, review_required=True),
                            step("b", depends_on=["a"])], TEAM, assistance_routes=ROUTES)
        first, = plan.advance()
        self.assertEqual(first.delivery_key, "plan:a:1")
        plan.receive("a", "need_information", "Which site?")
        plan.supplement("Site A")
        again, = plan.advance()
        self.assertEqual((again.delivery_key, again.assistance), ("plan:a:2", GRANT))
        plan.receive("a", "completed", "A done")
        before = plan.model_dump()
        with self.assertRaises(PlanError):
            plan.revise([step("c", assistance=GRANT)], TEAM, assistance_routes={})
        self.assertEqual(plan.model_dump(), before)
        plan.revise([step("c", depends_on=["a"])], TEAM, assistance_routes={})
        self.assertEqual(plan.steps[0].assistance, GRANT)
        self.assertFalse(plan.steps[1].assistance.enabled)

    def test_batch_cannot_inherit_grants(self):
        targets = [{"id": "1"}, {"id": "2"}]
        with self.assertRaises(PlanError):
            Plan.create([step("a", targets=targets, assistance=GRANT)], TEAM, assistance_routes=ROUTES)
        plan = Plan.create([step("a", target=targets[0], assistance=GRANT), step("b", target=targets[1])],
                           TEAM, assistance_routes=ROUTES)
        plan.group_independent(BatchPolicy(frozenset({"Analyst"})))
        self.assertEqual([s.assistance.enabled for s in plan.steps], [True, False])


class StepToolTests(IsolatedAsyncioTestCase):
    async def test_question_returns_one_level_at_a_time_until_leader_asks_user(self):
        class Planner(ScriptedModel):
            async def generate_structured_output(self, messages, structured_model, **kwargs):
                fields = structured_model.model_fields
                if "steps" in fields:
                    work = step("check", assistance=GRANT).model_dump(mode="json")
                    return StructuredResponse(content={"action": "create", "steps": [work]})
                if "remaining" in fields:
                    if "Site-4" in str(messages):
                        return StructuredResponse(content={"action": "supplement", "instruction": "Use Site-4"})
                    return StructuredResponse(content={"action": "clarify", "clarification": {"question": "Which site?"}})
                return await super().generate_structured_output(messages, structured_model, **kwargs)

        def analyze(messages, tools):
            results = [b for m in messages for b in m.get_content_blocks("tool_result") if b.name == ASSIST_TOOL]
            if not results:
                goal = "Read Site-4" if "Site-4" in str(messages) else "Read"
                return call_tools(tool_call(ASSIST_TOOL, agent="reader", objective=goal))
            if "need_information" in str(results[-1].output):
                return call_tools(tool_call(ASK_REQUESTER_TOOL, question="Site required for this check"))
            return text_response("Verified 42")

        def lookup() -> str:
            """Read the current value."""
            return "42"

        def read(messages, tools):
            if "Site-4" not in str(messages):
                return call_tools(tool_call(ASK_REQUESTER_TOOL, question="Please specify the site"))
            if not any(m.get_content_blocks("tool_result") for m in messages):
                return call_tools(tool_call("lookup"))
            return text_response("42")

        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "team")) as store:
            prompt = Path(tmp) / "member.md"
            prompt.write_text("---\ndescription: Read data\n---\nCheck the data.", encoding="utf8")
            members = (
                MemberRegistration(AgentRole("analyst", "Analyst", prompt), lambda *_: (),
                                   model=ScriptedModel(analyze)),
                MemberRegistration(AgentRole("reader", "Reader", prompt),
                                   lambda *_: [FunctionTool(lookup, is_read_only=True)],
                                   model=ScriptedModel(read), assistance_tools=frozenset({"lookup"})),
            )
            policy = CommunicationPolicy(mode="controlled", routes={"analyst": ["reader"]})
            async with TeamApp(members=members, communication=policy).open(
                store, Planner(lambda *_: text_response("All done."))
            ) as app, asyncio.timeout(15):
                task = await app.sessions.submit("room", "Check", mode="plan")
                while not (card := app.sessions.get("room").clarification):
                    self.assertTrue(app.sessions.get("room").busy)
                    await asyncio.sleep(.02)
                self.assertEqual(card.question, "Which site?")
                await app.interactions.answer("room", Answer(
                    kind="text", value="Site-4", reply_id=card.reply_id, tool_call_id=card.tool_call_id,
                ))
                while (view := app.sessions.get("room")).busy:
                    self.assertIsNone(view.clarification)
                    await asyncio.sleep(.02)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
                self.assertEqual(view.jobs[0].plan["steps"][0]["round"], 2)
                events = store.history.events(task.root_job_id, 0, 300)
                self.assertEqual([(e.actor, e.name) for e in events if e.kind == "tool_call" and
                                  e.name in {ASK_REQUESTER_TOOL, "ask_user"}], [
                    ("Reader", ASK_REQUESTER_TOOL), ("Analyst", ASK_REQUESTER_TOOL), ("Leader", "ask_user"),
                ])
                self.assertEqual([e.status for e in events if e.kind == "assistance_result"],
                                 ["need_information", "completed"])
                self.assertEqual([e.status for e in events if e.kind == "report"], ["need_information", "completed"])

    async def test_same_expert_loses_previous_grant_and_cannot_borrow_another_role(self):
        seen = []

        class Planner(ScriptedModel):
            async def generate_structured_output(self, messages, structured_model, **kwargs):
                if "steps" in structured_model.model_fields:
                    steps = [step("s1", assistance=GRANT), step("s2", depends_on=["s1"])]
                    return StructuredResponse(content={"action": "create",
                                                       "steps": [s.model_dump(mode="json") for s in steps]})
                return await super().generate_structured_output(messages, structured_model, **kwargs)

        def analyze(messages, tools):
            functions = {item["function"]["name"]: item["function"] for item in tools}
            self.assertIn(ASK_REQUESTER_TOOL, functions)
            self.assertFalse({"ask_leader", "ask_user", "report_to_leader", "report_to_requester"} & functions.keys())
            schema = functions.get(ASSIST_TOOL)
            seen.append(schema["parameters"]["properties"]["agent"]["enum"] if schema else [])
            return text_response("Read the available evidence.")

        with TemporaryDirectory() as tmp, closing(TestStorage(Path(tmp) / "team")) as store:
            prompt = Path(tmp) / "member.md"
            prompt.write_text("---\ndescription: Reader\n---\nRead.", encoding="utf8")
            members = tuple(MemberRegistration(AgentRole(name.lower(), name, prompt), lambda *_: (),
                                               model=ScriptedModel(analyze))
                            for name in ("Analyst", "Reader", "Other"))
            policy = CommunicationPolicy(mode="controlled", routes={"analyst": ["reader", "other"]})
            async with TeamApp(members=members, communication=policy).open(
                store, Planner(lambda *_: text_response("All done."))
            ) as app, asyncio.timeout(15):
                submitted = await app.sessions.submit("s", "Check both", mode="plan")
                while (view := app.sessions.get("s")).busy:
                    await asyncio.sleep(.02)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
                self.assertEqual(seen, [["reader"], []])
                events = app.tasks.history("s", submitted.root_job_id)
                self.assertEqual(sum(e.kind == "report" for e in events), 2)
                self.assertFalse(any(e.kind == "assistance_request" for e in events))
