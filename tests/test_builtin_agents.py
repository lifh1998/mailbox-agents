"""一次性内置 Agent 与团队应用入口。"""

import asyncio
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import AssistantMsg, TextBlock, ThinkingBlock, UserMsg
from pydantic import BaseModel, ValidationError

from core.agents.model_calls import StatelessAgent
from core.schemas import Clarification
from core.team import AgentRole, MemberRegistration
from core.team.strategies.plan import PlanDraft
from service import TeamApp
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class Choice(BaseModel):
    value: str


class BuiltinAgentTests(IsolatedAsyncioTestCase):
    async def test_projected_context_excludes_thinking_and_does_not_mutate_input(self):
        prior = AssistantMsg("helper", [ThinkingBlock(thinking="hidden"), TextBlock(text="public")])

        def respond(messages, tools):
            self.assertFalse(tools)
            self.assertFalse(any(msg.get_content_blocks("thinking") for msg in messages))
            self.assertIn("public", [msg.get_text_content() for msg in messages])
            return text_response("done")

        agent = StatelessAgent("摘要", "提取可见内容")
        result = await agent.text(ScriptedModel(respond), [prior, UserMsg("user", "摘要")])
        self.assertEqual(result, "done")
        self.assertEqual(len(prior.content), 2)

    async def test_open_question_and_generated_ids_survive_the_agent_schema(self):
        class Clarifier(ScriptedModel):
            async def __call__(self, messages, **kwargs):
                return call_tools(tool_call(
                    "GenerateStructuredOutput", action="clarify",
                    clarification={"question": "选择范围？", "options": self.options},
                ))

        model = Clarifier(lambda *_: None)
        agent = StatelessAgent("规划", "澄清范围")
        for options, ids in [(None, []), ([{"label": "全部"}, {"id": "some", "label": "部分"}], ["option-1", "some"])]:
            model.options = options
            draft = await agent.run(model, [UserMsg("user", "调整范围")], PlanDraft)
            question = draft.clarification
            self.assertEqual([c.id for c in question.options], ids)
            self.assertEqual(question, Clarification.model_validate_json(question.model_dump_json()))
        with self.assertRaises(ValidationError):
            Clarification(question="范围？", options=[{"label": "全部"}, {"label": "全部"}])

    async def test_one_context_per_request_with_only_output_tool(self):
        seen = []

        class Echo(ScriptedModel):
            async def __call__(self, messages, *, tools, **kwargs):
                inputs = [m.get_text_content() for m in messages if m.role == "user"]
                seen.append((inputs, [t["function"]["name"] for t in tools]))
                await asyncio.sleep(.01)
                return call_tools(tool_call("GenerateStructuredOutput", value=inputs[0]))

        model = Echo(lambda *_: None)
        role = StatelessAgent("选择", "仅提取当前请求")
        answers = await asyncio.gather(*(
            role.run(model, [UserMsg("user", value)], Choice) for value in ("A", "B")
        ))
        self.assertEqual([answer.value for answer in answers], ["A", "B"])
        self.assertCountEqual(seen, [([value], ["GenerateStructuredOutput"]) for value in ("A", "B")])

    async def test_team_owns_dynamic_resources_but_not_callers_store(self):
        changes = []
        with TemporaryDirectory() as temp, closing(TestStorage(Path(temp) / "test.db")) as store:
            role_file = Path(temp) / "docs.md"
            role_file.write_text("---\ndescription: Review text\n---\nCheck facts.", encoding="utf-8")
            reviewer = MemberRegistration(AgentRole("editor", "Editor", role_file), lambda *_: ())

            @asynccontextmanager
            async def members():
                changes.append("open")
                try:
                    yield (reviewer,)
                finally:
                    changes.append("closed")

            app = TeamApp(load_members=members)
            with self.assertRaisesRegex(ValueError, "test exit"):
                async with app.open(store, ScriptedModel(lambda *_: None)) as runtime:
                    self.assertEqual(runtime.members, (reviewer,))
                    self.assertEqual(changes, ["open"])
                    self.assertFalse(runtime.service.get_session("doc").busy)
                    raise ValueError("test exit")
            self.assertEqual(changes, ["open", "closed"])
            self.assertEqual(store.session_jobs("doc"), [])

    async def test_invalid_output_gets_one_isolated_correction(self):
        seen = []

        class Correcting(ScriptedModel):
            async def __call__(self, messages, *, tools, **kwargs):
                seen.append([t["function"]["name"] for t in tools])
                args = {} if len(seen) == 1 else {"value": "fixed"}
                return call_tools(tool_call("GenerateStructuredOutput", **args))

        role = StatelessAgent("校验", "提取信息")
        result = await role.run(Correcting(lambda *_: None), [UserMsg("user", "测试")], Choice)
        self.assertEqual(result.value, "fixed")
        self.assertEqual(seen, [["GenerateStructuredOutput"]] * 2)
