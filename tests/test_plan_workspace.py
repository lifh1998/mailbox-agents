"""Plan 的规划、步骤复核与最终汇总都遵循当前运行角色的工作空间权限。"""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from pydantic import ValidationError

from core import AgentRole, MemberRegistration, TeamApp, Workspace
from core.adapters.sqlite import SQLiteStorage
from core.agents.mailbox import REPORT_TOOL
from core.agents.workspace import EXECUTE_PYTHON, LIST_FILES, PIN_FILE, SHARE_FILE, WRITE_FILE
from core.ports.sandbox import Sandbox, SandboxResult
from core.team.strategies.analysis import analysis_schema
from core.team.strategies.plan import PlanDraft, Review, WorkPlanDraft
from tests.model_fixtures import call_tools, text_response, tool_call
from tests.test_modes import ModeModel


class FakeSandbox(Sandbox):
    def __init__(self):
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def run(self, code: str, inputs: dict[str, str]) -> SandboxResult:
        self.calls.append((code, inputs))
        return SandboxResult(stdout="42\n")


class PlanToolContractTests(TestCase):
    def test_cannot_add_capabilities_or_widen_output_scope_through_a_decision(self):
        for base in (PlanDraft, WorkPlanDraft, Review):
            restricted = analysis_schema(base, frozenset({LIST_FILES, WRITE_FILE, SHARE_FILE, PIN_FILE}))
            for forbidden in (EXECUTE_PYTHON, SHARE_FILE, PIN_FILE, WRITE_FILE):
                with self.subTest(schema=base.__name__, action=forbidden), self.assertRaises(ValidationError):
                    restricted(action=forbidden, arguments={"code": "print(42)"})
            allowed = analysis_schema(base, frozenset({LIST_FILES, EXECUTE_PYTHON}))
            for forbidden in ({"scope": "user"}, {"scope": "session"}, {"files": {"orders": "host.csv"}}):
                with self.subTest(schema=base.__name__, arguments=forbidden), self.assertRaises(ValidationError):
                    allowed(action=EXECUTE_PYTHON, arguments={"code": "print(42)", **forbidden})


class WorkspaceModel(ModeModel):
    """检查 SDK 实际提供的动作和工具，并按脚本发出分析请求。"""

    def __init__(self, *, compute: bool):
        super().__init__()
        self.actions = []
        self.summary_tools = []
        self.respond = self.answer
        lookups = [{"action": LIST_FILES, "arguments": {}}]
        if compute:
            lookups.append({"action": EXECUTE_PYTHON, "arguments": {"code": "print(42)", "files": {}}})
        self.summary = list(lookups)
        self.decisions = [
            *lookups,
            {"action": "create", "steps": [{
                "id": "s1", "title": "Review", "agent": "Reader", "instruction": "Check",
                "depends_on": [], "review_required": True,
            }]},
            *lookups,
            {"action": "accept"},
        ]

    async def __call__(self, messages, *, tools, **kwargs):
        if len(tools) == 1 and tools[0]["function"]["name"] == "GenerateStructuredOutput":
            props = tools[0]["function"]["parameters"]["properties"]
            if "steps" in props or "remaining" in props:
                self.actions.append(set(props["action"]["enum"]))
        return await super().__call__(messages, tools=tools, **kwargs)

    def answer(self, messages, tools):
        names = {tool["function"]["name"] for tool in tools}
        if REPORT_TOOL in names:
            return call_tools(tool_call(REPORT_TOOL, content="Reviewed"))
        self.summary_tools.append(names)
        if self.summary:
            next_call = self.summary.pop(0)
            return call_tools(tool_call(next_call["action"], **next_call["arguments"]))
        return text_response("Done")


class PlanWorkspaceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.store = SQLiteStorage(path / "test.sqlite3")
        self.addCleanup(self.store.close)
        prompt = path / "reader.md"
        prompt.write_text("---\ndescription: Review notes\n---\nReview.", encoding="utf-8")
        self.reader = MemberRegistration(AgentRole("reader", "Reader", prompt), lambda *_: ())

    async def exercise(self, *, compute: bool):
        runner = FakeSandbox()
        policy = Workspace(sandbox=runner, python_roles=frozenset({"leader"} if compute else {"reader"}))
        model = WorkspaceModel(compute=compute)
        app = TeamApp(members=(self.reader,), workspace=policy)
        async with app.open(self.store, model) as team, asyncio.timeout(12):
            request = await team.sessions.submit("docs", "Review and verify", mode="plan")
            while (view := team.sessions.get("docs")).busy:
                self.assertIsNone(view.pending)
                await asyncio.sleep(.01)
            self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0].last_error)
            events = team.tasks.history("docs", request.root_job_id)

        expected = [LIST_FILES, EXECUTE_PYTHON] if compute else [LIST_FILES]
        allowed = set(expected)
        self.assertFalse(model.decisions)
        self.assertFalse(model.summary)
        self.assertEqual(len(model.summary_tools), len(expected) + 1)
        self.assertEqual(model.calls, ["PlanDraft"] * (len(expected) + 1) + ["Review"] * (len(expected) + 1))
        self.assertEqual(len(model.actions), len(model.calls))
        for actions in model.actions:
            self.assertFalse(actions & {SHARE_FILE, PIN_FILE, WRITE_FILE})
            self.assertEqual(actions & {EXECUTE_PYTHON, LIST_FILES}, allowed)
        for names in model.summary_tools:
            self.assertEqual(names, allowed)
        self.assertEqual(sum(event.kind == "assignment" for event in events), 1)
        calls = [event for event in events if event.kind == "tool_call" and event.name in allowed]
        self.assertEqual([event.name for event in calls], expected * 3)
        self.assertEqual([self.store.get_job(event.job_id).kind for event in calls],
                         [phase for phase in ("message", "inbox", "summary") for _ in expected])
        self.assertEqual(runner.calls, [("print(42)", {})] * (3 if compute else 0))
        self.assertEqual([e.name for e in events if e.kind == "tool_result" and e.name in allowed], expected * 3)
        for event in events:
            if event.kind == "tool_result" and event.name in allowed:
                status, _, payload = event.content.partition("\n")
                self.assertEqual(status, "success")
                value = json.loads(payload)
                if event.name == LIST_FILES:
                    self.assertEqual(value["files"], [])
                else:
                    self.assertEqual(value["stdout"], "42\n")

    async def test_plan_can_compute_in_all_phases_without_repeating_work(self):
        await self.exercise(compute=True)

    async def test_plan_can_list_files_but_not_compute_without_leader_authorization(self):
        await self.exercise(compute=False)
