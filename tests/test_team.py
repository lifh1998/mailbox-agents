from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from agentscope.message import ToolResultBlock, ToolResultState
from agentscope.model import StructuredResponse
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

from core.agents.approval import pending_calls
from core.agents.mailbox import ASK_LEADER_TOOL, ASK_TOOL, REPORT_TOOL, member_key
from core.agents.state import tag_reply
from core.runtime import SQLiteStorage
from core.schemas import Decision
from core.team import AgentRole, MemberRegistration
from service import create_team_service
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class TeamTests(IsolatedAsyncioTestCase):
    async def test_followup_delegation_needs_a_new_receipt(self):
        with TemporaryDirectory() as folder, closing(SQLiteStorage(Path(folder) / "team.sqlite3")) as store:
            prompt = Path(folder) / "editor.md"
            prompt.write_text("---\ndescription: Review documents.\n---\nReview changes.", encoding="utf-8")
            member = MemberRegistration(AgentRole("editor", "Editor", prompt), lambda *_: ())
            model = ScriptedModel(lambda *_: text_response("已委派，等待成员回复。"))
            plan = StructuredResponse(content={
                "action": "delegate", "assignments": [{"to": "Editor", "brief": "Review revision"}],
            })
            model.generate_structured_output = AsyncMock(side_effect=[
                StructuredResponse(content={"action": "direct"}),
                StructuredResponse(content={"action": "publish"}),
                plan, plan,
            ])
            service = create_team_service(store, model, members=[member])
            try:
                first = await service.ask("docs", "Explain the review process")
                await service.runtime.run(store.claim_job(first.job_id))
                self.assertEqual(service.get_job("docs", first.root_job_id).status, "succeeded")
                self.assertFalse(service.get_session("docs").jobs[0].delegated)
                # 分工投递只允许展示回执。成员回信前不再请求一次可能编造业务数据的模型答复。
                model.respond = Mock(return_value=text_response("An unverified business result."))
                second = await service.ask("docs", "Now review the revision")
                await service.runtime.run(store.claim_job(second.job_id))
                model.respond.assert_not_called()
                progress = service.get_session("docs").messages[-1].text
                self.assertIn("Editor", progress)
                self.assertNotIn("unverified", progress)
                root = service.get_job("docs", second.root_job_id)
                self.assertTrue(root.delegated)
                self.assertEqual([child.actor_session_key for child in root.children], [member_key("docs", "Editor")])
                self.assertTrue(service.get_session("docs").jobs[0].delegated)
                await service.cancel("docs", second.root_job_id)

                # 同一成员上轮曾收到信，不能代替本轮投递回执。
                third = await service.ask("docs", "Review one more revision")
                with patch.object(store, "send_mail", return_value=False), self.assertLogs(
                    "core.runtime.runner", level="ERROR",
                ):
                    await service.runtime.run(store.claim_job(third.job_id))
                root = service.get_job("docs", third.root_job_id)
                self.assertEqual(root.status, "failed")
                self.assertFalse(root.delegated)
                self.assertIn("未确认", root.last_error)
                self.assertEqual(service.get_session("docs").messages[-1].role, "user")
            finally:
                await service.shutdown()

    async def test_configured_member_owns_approval_and_reports_after_recovery(self):
        with TemporaryDirectory() as folder, closing(SQLiteStorage(Path(folder) / "team.sqlite3")) as store:
            prompt = Path(folder) / "editor.md"
            prompt.write_text(
                "---\ndescription: Publish reviewed release notes.\n---\n\nPreserve all headings.",
                encoding="utf-8",
            )
            role = AgentRole("editor", "Editor", prompt)
            writes = []

            def register(backend, job):
                def publish(text: str) -> str:
                    """Publish the approved text."""
                    backend.commit_effect(job, lambda _db: writes.append(text))
                    return "Published."

                return [FunctionTool(publish, permission=PermissionDecision(
                    behavior=PermissionBehavior.ASK, message="Publish the notes?",
                ))]

            def respond(messages, tools):
                tools = {schema["function"]["name"] for schema in tools}
                system = " ".join(m.get_text_content() for m in messages if m.role == "system")
                if ASK_TOOL in tools:
                    self.assertNotIn("publish", tools)
                    self.assertIn(role.load_description(), system)
                    self.assertNotIn(role.load_prompt(), system)
                    return text_response("The Editor finished the request.")
                self.assertEqual(tools, {"publish", ASK_LEADER_TOOL, REPORT_TOOL})
                self.assertIn(role.load_prompt(), system)
                results = {b.name for m in messages for b in m.get_content_blocks("tool_result")}
                if REPORT_TOOL in results:
                    return text_response("Sent to Leader.")
                if "publish" in results:
                    return call_tools(tool_call(REPORT_TOOL, content="Published the reviewed notes."))
                return call_tools(tool_call("publish", text="Release notes"))

            service = create_team_service(store, ScriptedModel(respond), members=(
                MemberRegistration(role, register, approval_tools=frozenset({"publish"}),
                                   approval_effect_tools=frozenset({"publish"}), retryable=True),
            ))
            try:
                turn = store.enqueue_message("docs", "Publish the notes", None)
                leader = store.claim_job(turn.job_id)
                actor = member_key("docs", role.name)
                store.send_mail(leader, actor, "Leader", "Publish the reviewed notes.", "assign:Editor")
                store.finish_job(leader, "succeeded")
                member, = store.pending_jobs()
                await service.runtime.run(store.claim_job(member.job_id))
                view = service.get_session("docs")
                self.assertIsNotNone(view.pending)
                self.assertEqual(writes, [])
                receipt = await service.decide("docs", Decision(reply_id=view.pending.reply_id, approved=True))
                decision = store.claim_job(receipt.job_id)
                self.assertEqual(decision.actor_session_key, actor)

                # 模拟写入成功、回信前重启。已有工具调用不应重复执行。
                state = store.load(actor)
                call, = pending_calls(state)
                store.commit_effect(decision, lambda _db: writes.append("Release notes"))
                call.state = "finished"
                state.append_context(role.name, [ToolResultBlock(
                    id=call.id, name=call.name, output="Published.", state=ToolResultState.SUCCESS,
                )])
                tag_reply(state, decision)
                store.checkpoint_job(decision, state)
                store.recover_jobs(now=time() + 1000)
                await service.runtime.run(store.claim_job(decision.job_id))
                report, = store.pending_jobs()
                self.assertEqual(report.payload["report"]["outcome"]["state"], "succeeded")
                self.assertEqual(report.actor_session_key, "docs")
                await service.runtime.run(store.claim_job(report.job_id))
                self.assertEqual(store.get_job(turn.root_job_id).status, "succeeded")
                self.assertEqual(writes, ["Release notes"])
                self.assertEqual(service.get_session("docs").messages[-1].text, "The Editor finished the request.")
            finally:
                await service.shutdown()
