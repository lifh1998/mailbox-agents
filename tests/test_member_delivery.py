"""同一角色连续收信、审批续接与缺失回执的回归。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import HintBlock, TextBlock, ToolResultBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

from core import AgentRole, MemberRegistration
from core.adapters.sqlite import SQLiteStorage
from core.agents.mailbox import ASK_LEADER_TOOL, REPORT_TOOL, letter_text, member_key
from core.agents.mailbox.tools import report_key
from core.schemas import Decision
from service import create_team_service
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class MemberDeliveryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        self.store = SQLiteStorage(path / "jobs.db")
        self.addCleanup(self.store.close)
        prompt = path / "editor.md"
        prompt.write_text("---\ndescription: Review documents\n---\nEdit one document.", encoding="utf-8")
        self.writes = []
        self.calls = []
        self.post_delivery_calls = 0

        def publish(title: str) -> str:
            """Publish one document."""
            self.writes.append(title)
            return "Published"

        def respond(messages, tools):
            blocks = [block for message in messages for block in message.content]
            names = {t["function"]["name"] for t in tools}
            results = {block.name for block in blocks if isinstance(block, ToolResultBlock)}
            if results & {REPORT_TOOL, ASK_LEADER_TOOL}:
                self.post_delivery_calls += 1
                return text_response("previous closing text")
            self.calls.append((blocks, names))
            return self.respond(results)

        member = MemberRegistration(
            AgentRole("editor", "Editor", prompt),
            tools=lambda *_: [FunctionTool(publish, permission=PermissionDecision(
                behavior=PermissionBehavior.ASK, message="Confirm?",
            ))],
            approval_tools=frozenset({"publish"}),
        )
        self.service = create_team_service(self.store, ScriptedModel(respond), members=(member,))
        self.addAsyncCleanup(self.service.shutdown)

    def assign(self, room, *letters, mode="react"):
        leader = self.store.claim_job(self.store.enqueue_message(room, "review", None, mode).job_id)
        for n, letter in enumerate(letters, 1):
            self.store.send_mail(leader, member_key(room, "Editor"), "Leader", letter, f"assign-{n}")
        self.store.finish_job(leader, "succeeded")
        return [job for job in self.store.pending_jobs() if job.root_job_id == leader.root_job_id]

    async def run_job(self, job):
        claimed = self.store.claim_job(job.job_id)
        self.assertIsNotNone(claimed)
        await self.service.runtime.run(claimed)
        return self.store.get_job(job.job_id)

    async def test_react_and_plan_only_deliver_current_assignment_to_same_member(self):
        self.respond = lambda _: call_tools(tool_call(REPORT_TOOL, content="reviewed"))
        for mode in ("react", "plan"):
            with self.subTest(mode=mode):
                first, second = self.assign(mode, "old assignment", "current assignment", mode=mode)
                self.assertEqual((await self.run_job(first)).status, "succeeded")
                self.assertEqual((await self.run_job(second)).status, "succeeded")
                blocks, _ = self.calls[-1]
                letters = [letter_text(b) for b in blocks if isinstance(b, HintBlock) and b.source == "Leader"]
                self.assertEqual(len(letters), 1)
                self.assertIn("current assignment", letters[0])
                self.assertFalse(any(isinstance(b, TextBlock) and "previous closing" in b.text for b in blocks))
                self.assertTrue(all(self.store.has_delivery(job, report_key(job)) for job in (first, second)))
                self.assertEqual(self.post_delivery_calls, 0)

    async def test_missing_delivery_gets_one_correction_with_original_tools_and_no_draft(self):
        job, = self.assign("plain", "review new file")
        self.respond = lambda _: (text_response("invented completion") if len(self.calls) == 1
                                  else call_tools(tool_call(ASK_LEADER_TOOL, question="Which file?")))
        settled = await self.run_job(job)
        self.assertEqual(settled.status, "succeeded", settled.last_error)
        self.assertEqual(len(self.calls), 2)
        blocks, tools = self.calls[-1]
        self.assertIn("publish", tools)
        self.assertFalse(any(isinstance(b, TextBlock) and "invented" in b.text for b in blocks))
        self.assertTrue(self.store.has_delivery(job, report_key(job)))
        report, = self.store.pending_jobs()
        self.assertEqual(report.payload["report_kind"], "need_information")

    async def test_approval_continuation_corrects_only_the_report_then_opens_next_assignment(self):
        for approved in (False, True):
            room = f"decision-{approved}"
            self.calls.clear()
            first, second = self.assign(room, "approve first file", "independent second file")

            def respond(results):
                if "publish" not in results:
                    return call_tools(tool_call("publish", title="first"))
                if len(self.calls) == 2:
                    return text_response("I already reported the decision")
                return call_tools(tool_call(REPORT_TOOL, content="approval result"))

            self.respond = respond
            parked = await self.run_job(first)
            self.assertEqual(parked.status, "waiting_approval")
            receipt = await self.service.decide(room, Decision(reply_id=parked.reply_id, approved=approved))
            decision = await self.run_job(self.store.get_job(receipt.job_id))
            self.assertEqual(decision.status, "succeeded", decision.last_error)
            self.assertEqual(self.calls[-1][1], {ASK_LEADER_TOOL, REPORT_TOOL})
            self.assertTrue(self.store.has_delivery(decision, report_key(decision)))
            self.respond = lambda _: call_tools(tool_call(REPORT_TOOL, content="second independent result"))
            self.assertEqual((await self.run_job(second)).status, "succeeded")
            blocks, _ = self.calls[-1]
            history = "\n".join(b.text for b in blocks if isinstance(b, TextBlock))
            self.assertIn("approve first file", history)
            # 后续记忆只携带正式回执，原始模型措辞仍可在工具调用事件中追溯。
            self.assertNotIn("approval result", history)
            events = self.store.history.events(first.root_job_id, 0, 100)
            self.assertTrue(any(e.kind == "tool_call" and e.name == REPORT_TOOL and "approval result" in e.content
                                for e in events))
            self.assertTrue(any(e.kind == "report" and "approval result" not in e.content for e in events))
            self.assertIn("用户已同意" if approved else "用户已拒绝", history)
            self.assertNotIn("independent second file", history)
            self.assertFalse(any(isinstance(b, ToolResultBlock) and b.name == "publish" for b in blocks))
            self.assertEqual(self.writes, ["first"] if approved else [])

    async def test_two_empty_promises_do_not_become_a_report(self):
        job, = self.assign("no-delivery", "review")
        self.respond = lambda _: text_response("Already reported")
        settled = await self.run_job(job)
        self.assertEqual(settled.status, "failed")
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.store.has_delivery(job, report_key(job)))
        self.assertEqual(self.store.pending_jobs(), [])

    async def test_model_cannot_reexecute_an_approved_tool_while_repairing_delivery(self):
        job, = self.assign("repeat", "publish once")

        def respond(results):
            if "publish" in results and len(self.calls) == 2:
                return text_response("Reported")
            # 即使模型无视补信时的工具清单，运行时仍需拦截该写入。
            return call_tools(tool_call("publish", title="once"))

        self.respond = respond
        parked = await self.run_job(job)
        receipt = await self.service.decide("repeat", Decision(reply_id=parked.reply_id, approved=True))
        decision = await self.run_job(self.store.get_job(receipt.job_id))
        self.assertEqual(decision.status, "failed")
        self.assertIn("已拦截", decision.last_error)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.writes, ["once"])
        self.assertIsNone(self.service.get_session("repeat").pending)
        self.assertFalse(self.store.has_delivery(decision, report_key(decision)))
