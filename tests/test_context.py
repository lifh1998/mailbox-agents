"""用真实 AgentScope 运行循环与临时 PostgreSQL 检查模型实际看到的记忆。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import HintBlock, ToolCallBlock, ToolResultBlock, ToolResultState
from agentscope.model import StructuredResponse
from agentscope.tool import FunctionTool

from core import AgentRole, MemberRegistration
from core.agents.context.compression import ContextSummary
from core.agents.mailbox import ASK_LEADER_TOOL, REPORT_TOOL, member_key
from core.agents.tools.compress_context import COMPRESS_TOOL
from core.schemas import Answer
from core.team.strategies.mode import ModeChoice
from core.team.strategies.plan import PlanDraft
from core.team.strategies.react import LeaderPlan
from service import create_team_service
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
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
        self.decisions = []
        self.fail = False

    def answer(self, messages, tools):
        names = {t["function"]["name"] for t in tools}
        self.inputs.append((messages, names))
        blocks = [b for m in messages for b in m.content]
        if REPORT_TOOL in names:
            if any(isinstance(b, HintBlock) and "ask again" in str(b.hint) for b in blocks):
                return call_tools(tool_call(ASK_LEADER_TOOL, question="Which version?"))
            if "lookup" in names and "stage result" not in body(messages):
                return call_tools(tool_call("lookup"))
            return call_tools(tool_call(REPORT_TOOL, content="reported answer"))
        if body(messages).endswith("clarify") and not any(isinstance(b, ToolResultBlock) for b in blocks):
            return call_tools(tool_call("ask_user", question="Which revision?"))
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
        if structured_model is LeaderPlan:
            self.decisions.append(body(messages))
            if len(self.decisions) == 1:
                return StructuredResponse(content={"action": COMPRESS_TOOL})
            return StructuredResponse(content={"action": "direct"})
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

    async def test_leader_can_compress_before_deciding_when_members_are_registered(self):
        await self.ask("older")
        await self.ask("recent")
        await self.close()
        self.open((self.member("Editor"),))
        await self.ask("compact")
        first, second = self.model.decisions
        self.assertIn("older", first)
        self.assertNotIn("older", second)
        self.assertIn("stage result", second)
        self.assertIn("compact", second)
        self.assertFalse(self.store.pending_jobs())

    async def test_clarification_text_survives_rollover_without_an_active_tool(self):
        job = self.store.enqueue_message("room", "clarify", None)
        await self.service.runtime.run(self.store.claim_job(job.job_id))
        question = self.service.get_session("room").clarification
        accepted = await self.service.answer("room", Answer(
            reply_id=question.reply_id, tool_call_id=question.tool_call_id, kind="text", value="revision-2",
        ))
        await self.run_job(self.store.get_job(accepted.job_id))
        await self.ask("follow-up")
        seen = self.model.inputs[-1][0]
        self.assertIn("revision-2", body(seen))
        self.assertFalse(any(isinstance(b, ToolResultBlock) for m in seen for b in m.content))
        for n in range(3):
            await self.ask(f"follow-up {n}")
        summary, = self.model.summaries
        self.assertIn("Which revision?", summary)
        self.assertIn("revision-2", summary)
        self.assertNotIn("ask_user", summary)

    async def test_manual_tool_with_nothing_to_summarize_keeps_question_and_skips_model(self):
        await self.ask("compact")
        self.assertEqual(self.model.summaries, [])
        self.assertFalse(self.store.load("room").summary)
        self.assertIn("compact", body(self.model.inputs[-1][0]))
        self.assertEqual([m.text for m in self.service.get_session("room").messages], ["compact", "final answer"])

    async def test_legacy_summary_is_projected_once_and_never_made_a_chat_message(self):
        state = self.store.load("room")
        state.summary = "existing memory"
        self.store.save(state)
        await self.ask("continue")
        self.assertEqual(body(self.model.inputs[-1][0]).count("existing memory"), 1)
        self.assertEqual([m.text for m in self.service.get_session("room").messages], ["continue", "final answer"])

    def member(self, name, tools=lambda *_: []):
        prompt = self.path / (name + ".md")
        prompt.write_text("---\ndescription: Review notes\n---\nReview one note.", encoding="utf-8")
        return MemberRegistration(AgentRole(name.lower(), name, prompt), tools)

    async def assign(self, instruction, member="Editor", room="docs"):
        leader = self.store.claim_job(self.store.enqueue_message(room, "Review", None).job_id)
        self.store.send_mail(leader, member_key(room, member), "Leader", instruction, "assign")
        self.store.finish_job(leader, "succeeded")
        assignment, = self.store.pending_jobs()
        await self.run_job(assignment)
        report, = self.store.pending_jobs()
        self.store.finish_job(self.store.claim_job(report.job_id), "succeeded")
        return assignment

    async def test_member_sees_its_own_letters_across_roots_and_restarts(self):
        await self.close()
        members = (self.member("Editor"), self.member("Reader"))
        self.open(members)
        for i in range(4):
            await self.assign(f"assignment-{i}" + (" ask again" if i == 0 else ""))
        self.assertIn("Which version?", body(self.model.inputs[-1][0]))
        await self.assign("assignment-4")
        self.assertIn("Which version?", self.model.summaries[-1])
        self.assertIn("assignment-0", self.model.summaries[-1])
        self.assertNotIn("assignment-1", self.model.summaries[-1])
        state = self.store.load(member_key("docs", "Editor"))
        self.assertTrue(state.summary)
        self.assertFalse(state.context)
        await self.close()
        self.open(members)
        await self.assign("assignment-5")
        seen, names = self.model.inputs[-1]
        self.assertNotIn(COMPRESS_TOOL, names)
        self.assertIn("stage result 2", body(seen))
        self.assertIn("assignment-2", body(seen))
        self.assertIn("reported answer", body(seen))
        self.assertNotIn("assignment-0", body(seen))
        self.assertFalse(any(isinstance(b, ToolResultBlock) for m in seen for b in m.content))
        for other, room in (("Reader", "docs"), ("Editor", "another")):
            await self.assign("new work", other, room)
            seen = body(self.model.inputs[-1][0])
            self.assertNotIn("assignment-", seen)
            self.assertNotIn("stage result", seen)

    async def test_oversized_member_result_is_summarized_without_losing_receipt(self):
        await self.close()
        def lookup() -> str:
            """Look up notes."""
            return "raw-record-" * 3000

        self.model.context_size = 8192
        self.open((self.member("Editor", lambda *_: [FunctionTool(lookup, is_read_only=True)]),))
        job = await self.assign("read these notes")
        seen = self.model.inputs[-1][0]
        self.assertTrue(self.model.summaries)
        self.assertIn("stage result", body(seen))
        self.assertTrue(any(isinstance(b, HintBlock) and "read these notes" in str(b.hint)
                            for m in seen for b in m.content))
        self.assertFalse(any(isinstance(b, (ToolCallBlock, ToolResultBlock)) and b.name == "lookup"
                             for m in seen for b in m.content))
        events = self.store.history.events(job.root_job_id, 0, 100)
        self.assertEqual(sum(e.kind == "tool_call" and e.name == "lookup" for e in events), 1)
        self.assertTrue(any(e.kind == "tool_result" and "raw-record-" in e.content for e in events))
        await self.assign("new request")
        self.assertNotIn("stage result", body(self.model.inputs[-2][0]))
