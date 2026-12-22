"""同一角色连续收信、审批续接与缺失回执的回归。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.message import HintBlock, TextBlock, ToolResultBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

from core import AgentRole, MemberRegistration
from core.agents.mailbox import ASK_REQUESTER_TOOL, MemberMailbox, letter_text, member_key
from core.agents.mailbox.tools import report_key
from core.schemas import Decision
from service import create_team_service
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class MemberDeliveryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        self.store = TestStorage(path / "jobs.db")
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
            if ASK_REQUESTER_TOOL in results:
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
        self.respond = lambda _: text_response("reviewed")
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

    async def test_question_goes_to_requester_without_an_extra_model_round(self):
        job, = self.assign("plain", "review new file")
        self.respond = lambda _: call_tools(tool_call(ASK_REQUESTER_TOOL, question="Which file?"))
        settled = await self.run_job(job)
        self.assertEqual(settled.status, "succeeded", settled.last_error)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], {"publish", ASK_REQUESTER_TOOL})
        self.assertEqual(self.post_delivery_calls, 0)
        self.assertTrue(self.store.has_delivery(job, report_key(job)))
        report, = self.store.pending_jobs()
        self.assertEqual(report.payload["report_kind"], "need_information")
        self.assertEqual(report.actor_session_key, job.conversation_id)

    async def test_lost_worker_after_answer_checkpoint_only_redelivers_the_answer(self):
        class ProcessLost(BaseException):
            pass

        job, = self.assign("restart", "read document")
        self.respond = lambda _: text_response("final document status")
        with patch.object(MemberMailbox, "report_to_requester", side_effect=ProcessLost):
            with self.assertRaises(ProcessLost):
                await self.service.runtime.run(self.store.claim_job(job.job_id, retryable=False))
        self.assertFalse(self.store.has_delivery(job, report_key(job)))
        self.store.release_claims()
        self.store.recover_jobs()
        self.assertEqual((await self.run_job(job)).status, "succeeded")
        self.assertEqual(len(self.calls), 1)
        delivery, = self.store.pending_jobs()
        self.assertEqual(delivery.payload["report"]["content"], "final document status")
        self.assertEqual(delivery.payload["source_job_id"], job.job_id)

    async def test_approval_continuation_uses_receipts_and_opens_next_assignment(self):
        for approved in (False, True):
            room = f"decision-{approved}"
            self.calls.clear()
            first, second = self.assign(room, "approve first file", "independent second file")

            def respond(results):
                if "publish" not in results:
                    return call_tools(tool_call("publish", title="first"))
                return text_response("approval result")

            self.respond = respond
            parked = await self.run_job(first)
            self.assertEqual(parked.status, "waiting_approval")
            receipt = await self.service.decide(room, Decision(reply_id=parked.reply_id, approved=approved))
            decision = await self.run_job(self.store.get_job(receipt.job_id))
            self.assertEqual(decision.status, "succeeded", decision.last_error)
            self.assertEqual(len(self.calls), 2)
            self.assertTrue(self.store.has_delivery(decision, report_key(decision)))
            self.respond = lambda _: text_response("second independent result")
            self.assertEqual((await self.run_job(second)).status, "succeeded")
            blocks, _ = self.calls[-1]
            history = "\n".join(b.text for b in blocks if isinstance(b, TextBlock))
            self.assertIn("approve first file", history)
            # 后续记忆只携带正式回执，原始模型措辞仍可在输出事件中追溯。
            self.assertNotIn("approval result", history)
            events = self.store.history.events(first.root_job_id, 0, 100)
            self.assertTrue(any(e.kind == "text" and "approval result" in e.content
                                for e in events))
            self.assertTrue(any(e.kind == "report" and "approval result" not in e.content for e in events))
            self.assertIn("用户已同意" if approved else "用户已拒绝", history)
            self.assertNotIn("independent second file", history)
            self.assertFalse(any(isinstance(b, ToolResultBlock) and b.name == "publish" for b in blocks))
            self.assertEqual(self.writes, ["first"] if approved else [])

    async def test_empty_or_forged_answer_never_enqueues_a_report(self):
        for i, text in enumerate(("  ", '{"content":"data","recipient":"bob"}',
                                  '{"content":"result","status":"rejected"}')):
            with self.subTest(text=text):
                job, = self.assign(f"invalid-{i}", "review")
                self.respond = lambda _: text_response(text)
                settled = await self.run_job(job)
                self.assertEqual(settled.status, "failed")
                self.assertFalse(self.store.has_delivery(job, report_key(job)))
                self.assertFalse(self.store.pending_jobs())

    async def test_business_json_with_status_is_ordinary_text(self):
        job, = self.assign("raw-json", "review")
        text = '{"status":"running","progress":60}'
        self.respond = lambda _: text_response(text)
        self.assertEqual((await self.run_job(job)).status, "succeeded")
        incoming, = self.store.pending_jobs()
        self.assertEqual(incoming.payload["report"]["content"], text)
        self.assertEqual(len(self.calls), 1)

    async def test_successful_approval_does_not_require_another_model_call_for_delivery(self):
        job, = self.assign("repeat", "publish once")

        def respond(results):
            if "publish" in results and len(self.calls) == 2:
                # 错误的交付格式不能覆盖已经提交的审批回执，尤其不能触发再次写入。
                return text_response('{"content":"fake","status":"rejected","attachments":["invalid"]}')
            return call_tools(tool_call("publish", title="once"))

        self.respond = respond
        parked = await self.run_job(job)
        receipt = await self.service.decide("repeat", Decision(reply_id=parked.reply_id, approved=True))
        decision = await self.run_job(self.store.get_job(receipt.job_id))
        self.assertEqual(decision.status, "succeeded", decision.last_error)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.writes, ["once"])
        self.assertIsNone(self.service.get_session("repeat").pending)
        self.assertTrue(self.store.has_delivery(decision, report_key(decision)))
        report, = self.store.pending_jobs()
        self.assertEqual(report.payload["report"]["outcome"]["state"], "succeeded")
        self.assertNotIn("fake", str(report.payload))
        self.assertNotIn("attachments", report.payload)
