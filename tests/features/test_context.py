"""上下文压缩、故障降级与结构化决策纠正。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, sentinel

from agentscope.message import SystemMsg, ToolCallBlock, ToolResultBlock, ToolResultState, UserMsg
from agentscope.model import StructuredResponse

from core import create_team_service
from core.features.context.compression import ContextSummary
from core.features.context.tools import COMPRESS_TOOL
from core.features.orchestration.mode import ModeChoice
from core.features.orchestration.plan import PlanDraft
from core.features.orchestration.react import LeaderPlan
from core.sdk.model_calls import decide
from tests.support.model import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


def body(messages):
    return "\n".join(m.get_text_content() for m in messages if m.role != "system")


class MemoryModel(ScriptedModel):
    def __init__(self):
        super().__init__(self.answer)
        self.inputs = []
        self.summaries = []
        self.route = []
        self.plans = []
        self.fail = False

    def answer(self, messages, tools):
        names = {t["function"]["name"] for t in tools}
        self.inputs.append((messages, names))
        blocks = [b for m in messages for b in m.content]
        if body(messages).endswith("compact") and not any(
            isinstance(b, ToolResultBlock) and b.name == COMPRESS_TOOL for b in blocks
        ):
            return call_tools(tool_call(COMPRESS_TOOL))
        return text_response("final answer")

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        if structured_model is ContextSummary:
            self.summaries.append(body(messages))
            if self.fail:
                raise RuntimeError("secret failure material")
            return StructuredResponse(content={"summary": f"stage result {len(self.summaries)}"})
        if structured_model is ModeChoice:
            self.route.append(body(messages))
            return StructuredResponse(content={"mode": "react"})
        if structured_model is PlanDraft:
            self.plans.append(body(messages))
            if len(self.plans) == 1:
                return StructuredResponse(content={"action": COMPRESS_TOOL})
            return StructuredResponse(content={"action": "direct", "answer": "plan complete"})
        return await super().generate_structured_output(messages, structured_model, **kwargs)


class ContextTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.model = MemoryModel()
        self.open()

    def open(self, members=()):
        self.store = TestStorage(self.path / "context.db")
        self.service = create_team_service(self.store, self.model, members=members)

    async def asyncTearDown(self):
        await self.close()

    async def close(self):
        await self.service.shutdown()
        self.store.close()

    async def run_job(self, job):
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        settled = self.store.get_job(job.job_id)
        self.assertEqual(settled.status, "succeeded", settled.last_error)

    async def ask(self, text, mode="react", room="room"):
        job = self.store.enqueue_message(room, text, None, mode)
        await self.run_job(job)
        return job

    async def test_rollover_before_auto_route_and_restore_without_dropping_chat(self):
        for n in range(4):
            await self.ask(f"question-{n}")
        self.assertFalse(self.model.summaries)
        await self.close()
        self.open()
        await self.ask("question-4", "auto")
        self.assertEqual(len(self.model.summaries), 1)
        self.assertIn("question-0", self.model.summaries[0])
        self.assertNotIn("question-1", self.model.summaries[0])
        for seen in (self.model.route[-1], body(self.model.inputs[-1][0])):
            self.assertEqual(seen.count("stage result 1"), 1)
            self.assertNotIn("question-0", seen)
            for n in range(1, 5):
                self.assertIn(f"question-{n}", seen)
        self.assertEqual(len(self.service.get_session("room").messages), 10)
        await self.ask("question-5")
        self.assertIn("stage result 1", self.model.summaries[-1])
        self.assertNotIn("question-0", self.model.summaries[-1])
        self.assertIn("question-1", self.model.summaries[-1])
        await self.ask("different", room="other")
        self.assertNotIn("stage result", body(self.model.inputs[-1][0]))

    async def test_manual_tool_in_react_and_plan_resumes_without_replaying_work(self):
        for mode in ("react", "plan"):
            with self.subTest(mode=mode):
                await self.ask("older", room=mode)
                await self.ask("recent", room=mode)
                job = await self.ask("compact", mode, mode)
                state = self.store.load(mode)
                reply = state.get_reply_message()
                calls = [b for b in reply.content if isinstance(b, ToolCallBlock) and b.name == COMPRESS_TOOL]
                self.assertEqual(len(calls), 1)
                self.assertTrue(any(isinstance(b, ToolResultBlock) and b.id == calls[0].id
                                    and b.state == ToolResultState.SUCCESS for b in reply.content))
                if mode == "react":
                    self.assertIn(COMPRESS_TOOL, self.model.inputs[-2][1])
                    self.assertNotIn(COMPRESS_TOOL, self.model.inputs[-1][1])
                    last = body(self.model.inputs[-1][0])
                else:
                    self.assertEqual(self.store.plans.get(job.root_job_id).phase, "completed")
                    last = self.model.plans[-1]
                self.assertIn("stage result", last)
                self.assertNotIn("older", last)
                self.assertIn("recent", last)
                self.assertIn("compact", last)
                self.assertEqual(len(self.service.get_session(mode).messages), 6)

    async def test_failed_summary_does_not_advance_cursor_or_leak_exception(self):
        for n in range(4):
            await self.ask(f"item-{n}")
        self.model.fail = True
        job = await self.ask("next")
        self.assertFalse(self.store.load("room").summary)
        self.assertEqual(len(self.service.get_session("room").messages), 10)
        events = self.store.history.events(job.root_job_id, 0, 100)
        self.assertFalse(any("secret failure material" in e.content for e in events))
        self.model.fail = False
        await self.ask("retry")
        self.assertIn("item-0", self.model.summaries[-1])
        self.assertIn("item-1", self.model.summaries[-1])


class ModelTraceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Mock(spec=["record_trace"])
        self.job = sentinel.job

    @property
    def events(self):
        return self.store.record_trace.call_args_list

    async def test_leader_exposes_only_the_validated_action_after_correction(self):
        class Correcting(ScriptedModel):
            attempts = 0

            async def __call__(self, messages, **kwargs):
                self.attempts += 1
                draft = {"action": "delegate"}
                if self.attempts == 2:
                    draft["assignments"] = [{"to": "Editor", "brief": "private-assignment"}]
                return call_tools(tool_call("GenerateStructuredOutput", **draft))

        choice = await decide(
            Correcting(lambda *_: None), [SystemMsg("system", "Select"), UserMsg("user", "private-input")],
            LeaderPlan, stage="首步决策", store=self.store, job=self.job,
        )
        self.assertEqual(choice.action, "delegate")
        self.assertEqual(len(self.events), 4)
        self.assertNotIn("private-", str(self.events))
        self.assertTrue(all("action" not in e.kwargs["attributes"] for e in self.events[:-1]))
        self.assertEqual(self.events[-1].kwargs["attributes"]["action"], "delegate")
        self.assertEqual(self.events[-1].kwargs["attributes"]["retry_of"], self.events[1].kwargs["span_id"])
