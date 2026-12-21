import asyncio
from contextlib import aclosing, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from agentscope.message import ToolCallBlock, ToolCallState, ToolResultBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool, Toolkit

from core.agents.approval import pending_calls
from core.agents.configuration import AgentConfiguration
from core.agents.mailbox import REPORT_TOOL, member_key, member_tools
from core.agents.mailbox.tools import report_key
from core.ports.bus import WakeSignal
from core.runtime import InMemoryConversationBus
from core.runtime.dispatch import WakeDispatcher
from core.runtime.runner import AgentRunner
from core.schemas import Decision
from core.team.roles import AgentRole, AgentTeam
from service import ConversationService
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage, connect


class AgentRunnerTests(IsolatedAsyncioTestCase):
    async def test_member_approval_returns_to_member_then_reports_to_leader(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = TestStorage(Path(folder.name) / "notes.db")
        self.addCleanup(store.close)
        writes = []

        def publish_notes(title: str, pages: int) -> str:
            """Publish the specified notes."""
            writes.append((title, pages))
            return "Published"

        def respond(messages, _tools):
            results = {b.name: b.state for m in messages for b in m.content if isinstance(b, ToolResultBlock)}
            if REPORT_TOOL in results:
                return text_response("Reported.")
            if "publish_notes" in results:
                return call_tools(tool_call(REPORT_TOOL, content=str(results["publish_notes"])))
            return call_tools(tool_call("publish_notes", title="Release notes", pages=2))

        def configure(job, bus):
            if job.actor_session_key == job.conversation_id:
                return AgentConfiguration("Leader", "Read reports.", ScriptedModel(
                    lambda _messages, _tools: text_response("Received."),
                ), Toolkit())
            tools = member_tools(store, bus, job, "Leader", "Editor")
            tools.append(FunctionTool(publish_notes, permission=PermissionDecision(
                behavior=PermissionBehavior.ASK, message="Publish?",
            )))
            return AgentConfiguration(
                "Editor", "Edit notes.", ScriptedModel(respond), Toolkit(tools=tools),
                approval_tools=frozenset({"publish_notes"}),
                required_delivery_key=report_key(job),
            )

        signal = AsyncMock(spec=WakeSignal)
        service = ConversationService(store, configure, entry_name="Leader", retryable=lambda _: True,
                                      wait_for_members=True, signal=signal)
        self.addAsyncCleanup(service.shutdown)
        for approved in (None, False, True):
            session = f"notes-{approved}"
            actor = member_key(session, "Editor")
            root = store.enqueue_message(session, "Prepare notes", None)
            leader = store.claim_job(root.job_id)
            store.send_mail(leader, actor, "Leader", "Prepare notes", "assign")
            store.finish_job(leader, "succeeded")
            member, = store.pending_jobs()
            await service.runtime.run(store.claim_job(member.job_id))
            pending = service.get_session(session).pending
            self.assertIsNotNone(pending)
            self.assertEqual(store.waiting_job(session, pending.reply_id).actor_session_key, actor)
            self.assertEqual(writes, [])
            if approved is None:
                await service.cancel(session, root.root_job_id)
                self.assertIsNone(service.get_session(session).pending)
                self.assertFalse(store.load(actor).has_awaiting_tool_calls())
                self.assertEqual(store.get_job(root.root_job_id).status, "cancelled")
                self.assertEqual(store.pending_jobs(), [])
                continue
            # 只有用户提交审批时广播唤醒。专家恢复并投递回信后，由运行时本地调度。
            signal.publish.reset_mock()
            receipt = await service.decide(session, Decision(reply_id=pending.reply_id, approved=approved))
            signal.publish.assert_awaited_once_with()
            continuation = store.claim_job(receipt.job_id)
            self.assertEqual(continuation.actor_session_key, actor)
            await service.runtime.run(continuation)
            signal.publish.assert_awaited_once_with()
            self.assertEqual(writes, [("Release notes", 2)] if approved else [])
            report, = store.pending_jobs()
            self.assertEqual(report.actor_session_key, session)
            self.assertEqual(report.payload["report"]["outcome"]["state"], "succeeded" if approved else "rejected")
            self.assertIn("工具执行成功" if approved else "操作未执行", store.unread_mail(report)[0][1].hint)
            self.assertTrue(any(e.kind == "tool_result" and e.name == "publish_notes"
                                and e.content.startswith("success" if approved else "denied")
                                for e in store.history.events(root.root_job_id, 0, 100)))
            await service.runtime.run(store.claim_job(report.job_id))
            self.assertEqual(store.get_job(root.root_job_id).status, "succeeded")

    async def test_conversation_service_runs_a_different_agent_configuration(self):
        with TemporaryDirectory() as folder, closing(TestStorage(Path(folder) / "notes.db")) as store:
            model = ScriptedModel(lambda _messages, _tools: text_response("Edited the notes."))

            def configure(_job, _bus):
                return AgentConfiguration("Editor", "You edit notes.", model, Toolkit())

            service = ConversationService(store, configure, entry_name="Editor", retryable=lambda _job: True)
            service.start()
            try:
                async with asyncio.timeout(5), aclosing(service.events("notes", "")) as events:
                    self.assertEqual((await anext(events))["type"], "snapshot")
                    accepted = await service.ask("notes", "Edit the notes")
                    async for event in events:
                        if event["type"] == "done":
                            self.assertEqual(event["data"]["agent"], "Editor")
                            break
                self.assertEqual(service.get_job("notes", accepted.root_job_id).status, "succeeded")
                self.assertEqual(service.get_session("notes").messages[-1].text, "Edited the notes.")
            finally:
                await service.shutdown()

    async def test_another_role_can_approve_its_own_tool(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "jobs.db"
        prompt = Path(folder.name) / "editor.md"
        prompt.write_text("You edit notes.", encoding="utf-8")
        team = AgentTeam(entry_role="editor", roles=(AgentRole("editor", "Editor", prompt),))
        store = TestStorage(path)
        self.addCleanup(store.close)
        with connect(path) as db:
            self.assertIsNone(db.execute("SELECT to_regclass('study_plans') AS table_id").fetchone()["table_id"])
        bus = InMemoryConversationBus("notes")
        writes = []
        allowed = frozenset({"publish_notes"})

        def publish_notes(text: str) -> str:
            """Publish notes after confirmation."""
            writes.append(text)
            return "Published"

        def respond(messages, _tools):
            if any(isinstance(block, ToolResultBlock) for msg in messages for block in msg.content):
                return text_response("Published")
            return call_tools(tool_call("publish_notes", text="Draft"))

        def snapshot(conversation):
            state = store.load(conversation)
            if pending_calls(state, allowed) and store.waiting_job(conversation, state.reply_id):
                return {"pending": {"tool": "publish_notes"}}
            return {}

        def configure(job):
            role = team.role_for(job)
            return AgentConfiguration(
                name=role.name, system_prompt=role.load_prompt(), model=ScriptedModel(respond),
                toolkit=Toolkit(tools=[FunctionTool(
                    publish_notes, permission=PermissionDecision(behavior=PermissionBehavior.ASK, message="Publish?"),
                )]), approval_tools=allowed,
            )

        dispatcher = WakeDispatcher(store, lambda job: runner.run(job), lambda _: True, lambda _: True)
        runner = AgentRunner(store, dispatcher, lambda _: bus, snapshot, configure)
        job = store.enqueue_message("notes", "Publish the notes", None)
        await runner.run(store.claim_job(job.job_id))
        parked = store.get_job(job.job_id)
        self.assertEqual(parked.status, "waiting_approval")
        self.assertEqual(store.load("notes").reply_id, parked.reply_id)
        self.assertEqual(writes, [])

        approval = None
        async with aclosing(bus.listen(f"{bus.generation}:0", lambda: {})) as events:
            async for event in events:
                if event["type"] == "approval":
                    approval = event["data"]
                elif event["type"] == "done":
                    self.assertEqual(event["data"]["pending"], {"tool": "publish_notes"})
                    break
        self.assertIsNotNone(approval)
        self.assertEqual(approval["agent"], "Editor")
        self.assertEqual(approval["reply_id"], parked.reply_id)
        self.assertEqual(approval["tool"], "publish_notes")

        decision = store.enqueue_decision("notes", parked.reply_id, True, None)
        await runner.run(store.claim_job(decision.job_id))
        self.assertEqual(store.get_job(decision.root_job_id).status, "succeeded")
        self.assertEqual(writes, ["Draft"])

    async def test_recovery_settles_applied_decisions_and_preserves_the_snapshot(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = TestStorage(Path(folder.name) / "jobs.db")
        self.addCleanup(store.close)
        tool_name = "publish_notes"

        def respond(_messages, _tools):
            self.fail("A settled decision should not call the model again")

        config = AgentConfiguration("Editor", "You edit notes.", ScriptedModel(respond), Toolkit(),
                                    approval_tools=frozenset({tool_name}))
        dispatcher = WakeDispatcher(store, lambda job: runner.run(job), lambda _: True, lambda _: True)
        runner = AgentRunner(store, dispatcher, InMemoryConversationBus, lambda _: {}, lambda _: config)

        for approved in (True, False):
            with self.subTest(approved=approved):
                conversation = "approved-notes" if approved else "denied-notes"
                state = AgentState(session_id=conversation, reply_id="original-reply")
                call = ToolCallBlock(id="tool-call", name=tool_name, input="{}", state=ToolCallState.ASKING)
                state.append_context("Editor", [call])
                job = store.enqueue_message(conversation, "Edit these notes", None)
                store.finish_job(store.claim_job(job.job_id), "waiting_approval", state)
                decision = store.enqueue_decision(conversation, state.reply_id, approved, None)
                running = store.claim_job(decision.job_id)
                if approved:
                    store.commit_effect(running, lambda db: None)
                call.state = ToolCallState.FINISHED
                state.append_context("Editor", [ToolResultBlock(
                    id=call.id, name=tool_name, output="Tool result",
                    state=ToolResultState.SUCCESS if approved else ToolResultState.DENIED,
                )])
                store.checkpoint_job(running, state)

                store.recover_jobs(now=time() + 1000)
                await runner.run(store.claim_job(running.job_id))

                self.assertEqual(store.get_job(job.root_job_id).status, "succeeded")
                self.assertEqual(store.load(conversation).model_dump(), state.model_dump())

    async def test_an_approval_receipt_does_not_hide_a_failed_tool_call(self):
        with TemporaryDirectory() as folder, closing(TestStorage(Path(folder) / "notes.db")) as store:
            name = "publish_notes"
            allowed = frozenset({name})
            state = AgentState(session_id="notes", reply_id="reply")
            calls = [ToolCallBlock(id=key, name=name, input="{}", state=ToolCallState.ASKING)
                     for key in ("valid", "invalid")]
            state.append_context("Editor", [calls[0]])
            message = store.enqueue_message("notes", "Publish two notes", None)
            store.finish_job(store.claim_job(message.job_id), "waiting_approval", state)
            for call, result in zip(calls, (ToolResultState.SUCCESS, ToolResultState.ERROR)):
                decision = store.enqueue_decision("notes", state.reply_id, True, None, tool_call_id=call.id)
                claimed = store.claim_job(decision.job_id)
                store.commit_effect(claimed, lambda _db: None)
                call.state = ToolCallState.FINISHED
                state.append_context("Editor", [ToolResultBlock(id=call.id, name=name, output=str(result), state=result)])
                if call is calls[0]:
                    state.append_context("Editor", [calls[1]])
                    store.finish_job(claimed, "waiting_approval", state)
                else:
                    store.checkpoint_job(claimed, state)
            store.recover_jobs(now=time() + 1000)

            def respond(_messages, _tools):
                self.fail("A closed approval must be reconciled using its saved results")

            config = AgentConfiguration(
                "Editor", "You edit notes.", ScriptedModel(respond), Toolkit(),
                approval_tools=allowed, approval_effect_tools=allowed,
            )
            dispatcher = WakeDispatcher(store, lambda job: runner.run(job), lambda _: True, lambda _: True)
            runner = AgentRunner(store, dispatcher, InMemoryConversationBus, lambda _: {}, lambda _: config)
            await runner.run(store.claim_job(decision.job_id))
            self.assertTrue(store.get_job(decision.job_id).effect_committed)
            self.assertEqual(store.get_job(message.root_job_id).status, "interrupted")
