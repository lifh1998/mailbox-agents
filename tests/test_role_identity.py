"""角色改名后，持续使用原邮箱，展示及 SDK 断点只使用当前名册。"""

import json
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

from core.adapters.sqlite import SQLiteStorage
from core.agents.mailbox import ASK_TOOL, REPORT_TOOL
from core.agents.mailbox.tools import assignment_key
from core.domain.identity import conversation_key, member_key
from core.domain.plan import Plan, StepSpec
from core.team import AgentRole, MemberRegistration
from core.team.app import create_team_service
from core.team.execution import TeamExecution
from core.team.strategies.plan import PlanRouting
from core.team.strategies.react import LeaderRouting
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call


class RoleIdentityTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "roles.db"
        self.prompt = Path(folder.name) / "role.md"
        self.prompt.write_text("---\ndescription: Review documents\n---\nReview the draft.", encoding="utf-8")
        self.room = conversation_key("alice", "docs")
        self.address = member_key(self.room, "Editor")
        self.writes = []

    def member(self, name, *, role_id="review", legacy_name=None):
        def publish(text: str) -> str:
            """Publish a reviewed draft."""
            self.writes.append(text)
            return "Published."

        permission = PermissionDecision(behavior=PermissionBehavior.ASK, message="Publish?")
        return MemberRegistration(
            AgentRole(role_id, name, self.prompt, legacy_name=legacy_name),
            lambda *_: [FunctionTool(publish, permission=permission)],
            approval_tools=frozenset({"publish"}), retryable=True,
        )

    @asynccontextmanager
    async def team(self, name, *, legacy_name=None):
        def respond(messages, tools):
            available = {item["function"]["name"] for item in tools}
            if ASK_TOOL in available:
                return call_tools(tool_call(ASK_TOOL, to=name, brief="Publish the draft"))
            outputs = {b.name for m in messages for b in m.get_content_blocks("tool_result")}
            if "publish" not in outputs:
                return call_tools(tool_call("publish", text="Draft"))
            if REPORT_TOOL not in outputs:
                return call_tools(tool_call(REPORT_TOOL, content="Published"))
            return text_response("Sent")

        with closing(SQLiteStorage(self.path)) as store:
            member = self.member(name, legacy_name=legacy_name)
            service = create_team_service(store, ScriptedModel(respond), members=[member])
            try:
                yield store, service
            finally:
                await service.shutdown()

    async def test_queued_then_waiting_approval_survive_two_renames(self):
        async with self.team("Editor") as (store, service):
            first = await service.submit(self.room, "Publish")
            await service.runtime.run(store.claim_job(first.job_id))
            queued, = store.pending_jobs()
            self.assertEqual(queued.actor_session_key, self.address)

        async with self.team("Reviewer") as (store, service):
            member = store.claim_job(queued.job_id)
            self.assertEqual(member.member_name, "Reviewer")
            self.assertEqual(member.identity.role_id, "review")
            item = await store.artifacts.save(member, "lookup", "c", "read", "private notes")
            await service.runtime.run(member)
            pending = service.get(self.room).pending
            self.assertIsNotNone(pending)

        async with self.team("Publisher") as (store, service):
            view = service.get(self.room)
            self.assertEqual(view.pending, pending)
            self.assertEqual(view.working, ["Publisher"])
            self.assertEqual(service.get_job(self.room, member.job_id).actor_session_key, "docs::Publisher")
            approval = await service.interactions.approve(
                self.room, pending.reply_id, tool_call_id=pending.tool_call_id,
            )
            claim = store.claim_job(approval.job_id)
            self.assertEqual(claim.actor_session_key, self.address)
            self.assertEqual(store.artifacts.read(claim, item.result_id), "private notes")
            await service.runtime.run(claim)
            self.assertEqual(self.writes, ["Draft"])
            self.assertEqual(store.get_job(member.job_id).status, "succeeded")
            report, = store.pending_jobs()
            self.assertEqual(store.unread_mail(report)[0][1].source, "Publisher")

    async def test_explicit_legacy_address_and_deferred_plan_step(self):
        # 旧库仅记录展示名，首次绑定时使用显式旧名。
        with closing(SQLiteStorage(self.path)) as store:
            first = store.enqueue_message(self.room, "Check", None, "plan")
            leader = store.claim_job(first.job_id)
            plan = Plan.create([
                StepSpec(id="s1", title="Check", agent="Editor", instruction="Read the draft"),
            ], {"Editor"})
            store.save_execution_plan(leader, plan, "Leader")
            store.release_claims()
            with self.assertRaisesRegex(ValueError, "legacy_name"):
                store.bind_roles((self.member("Reviewer").role.identity(),))

        async with self.team("Reviewer", legacy_name="Editor") as (store, service):
            store.recover_jobs()
            resumed = store.claim_job(first.job_id)
            routing = PlanRouting(store, resumed, "Leader", {"Reviewer"})
            routing.plan = store.plans.get(first.root_job_id)
            self.assertEqual(routing.plan.steps[0].agent, "Reviewer")
            routing.ready = routing.plan.advance()
            with store.transaction():
                routing.commit()
                store.finish_job(resumed, "succeeded")
            item, = store.pending_jobs()
            self.assertEqual(item.actor_session_key, self.address)
            self.assertEqual(item.member_name, "Reviewer")
            self.assertEqual(service.get_job(self.room, first.root_job_id).plan["steps"][0]["agent"], "Reviewer")

    async def test_react_replay_preserves_original_receipt_key(self):
        async with self.team("Editor"):
            pass
        async with self.team("Reviewer") as (store, service):
            first = await service.submit(self.room, "Publish")
            leader = store.claim_job(first.job_id)
            routing = LeaderRouting(store, leader, {"Reviewer"})
            call = tool_call(ASK_TOOL, to="Editor", brief="Publish the draft")
            routing._prepare_calls([call])
            self.assertEqual(json.loads(call.input)["to"], "Reviewer")
            self.assertEqual(routing.required_mail, {assignment_key("Editor", 1)})
            await service.runtime.run(leader)
            member, = store.pending_jobs()
            self.assertTrue(store.has_delivery(leader, assignment_key("Editor", 1)))
            self.assertEqual(member.actor_session_key, self.address)
            self.assertEqual(member.member_name, "Reviewer")

    async def test_alias_cannot_transfer_to_another_role_and_conflict_rolls_back(self):
        async with self.team("Editor"):
            pass
        async with self.team("Reviewer"):
            pass
        with closing(SQLiteStorage(self.path)) as store:
            for name in ("Editor", "Reviewer"):
                with self.assertRaisesRegex(ValueError, "其他角色 ID"):
                    store.bind_roles((
                        self.member("Publisher").role.identity(),
                        self.member(name, role_id="other").role.identity(),
                    ))
                self.assertEqual(store.member_display("Editor"), "Reviewer")
        with closing(SQLiteStorage(self.path)) as store:
            self.assertEqual(store.member_display("Editor"), "Reviewer")

    async def test_two_unbound_legacy_mailboxes_cannot_merge(self):
        with closing(SQLiteStorage(self.path)) as store:
            leader = store.claim_job(store.enqueue_message(self.room, "Review", None).job_id)
            for name in ("Editor", "Reviewer"):
                store.send_mail(leader, member_key(self.room, name), "Leader", "Check", assignment_key(name, 1))
            with self.assertRaisesRegex(ValueError, "无法自动合并"):
                store.bind_roles((self.member("Reviewer", legacy_name="Editor").role.identity(),))

    async def test_empty_roster_rejects_pending_mail_but_allows_standalone_drivers(self):
        model = ScriptedModel(lambda *_: text_response("Hello"))
        TeamExecution(object(), model, (), "Leader")
        with self.assertRaisesRegex(TypeError, "bind_roles"):
            TeamExecution(object(), model, (self.member("Editor"),), "Leader")
        with closing(SQLiteStorage(self.path)) as store:
            leader = store.claim_job(store.enqueue_message(self.room, "Review", None).job_id)
            store.send_mail(leader, self.address, "Leader", "Review", "assign:Editor")
            with self.assertRaisesRegex(ValueError, "Editor"):
                create_team_service(store, model)
