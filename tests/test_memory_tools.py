"""在真实 AgentScope 执行循环中验证记忆工具、交互恢复与角色隔离。"""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from agentscope.message import ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool

from core import AgentRole, MemberRegistration, create_team_service
from core.agents.mailbox import ASK_REQUESTER_TOOL, member_key
from core.domain.identity import conversation_key
from core.domain.memory import MEMORY_READ_TOOLS, MEMORY_TOOLS, Memory
from core.memory import MemoryService
from tests.model_fixtures import _result_text, call_tools, text_response, tool_call
from tests.test_modes import ModeModel
from tests.support.postgres import TestStorage


class MemoryModel(ModeModel):
    def __init__(self):
        super().__init__()
        self.respond = self.next
        self.steps = []
        self.rounds = []
        self.results = {}
        self.actions = []

    async def __call__(self, messages, *, tools, **kwargs):
        if len(tools) == 1 and tools[0]["function"]["name"] == "GenerateStructuredOutput":
            props = tools[0]["function"]["parameters"]["properties"]
            if "steps" in props or "remaining" in props:
                self.actions.append(set(props["action"]["enum"]))
        return await super().__call__(messages, tools=tools, **kwargs)

    def next(self, messages, tools):
        names = {t["function"]["name"] for t in tools}
        self.rounds.append((names, "\n".join(m.get_text_content() for m in messages)))
        for msg in messages:
            for block in msg.get_content_blocks("tool_result"):
                self.results[block.name] = block
        if self.steps:
            return self.steps.pop(0)
        return text_response("Done")

    def call(self, name, **arguments):
        self.steps.append(call_tools(tool_call(name, **arguments)))

    def reply(self, text):
        self.steps.append(text_response(text))


class MemoryToolTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.path = Path(temp) / "test.db"
        self.prompt = Path(temp) / "role.md"
        self.prompt.write_text("---\ndescription: Review documents\n---\nReview.", encoding="utf-8")
        self.one = conversation_key("alice", "one")
        self.two = conversation_key("alice", "two")
        self.policy = Memory(auto_extract=False)
        self.model = MemoryModel()
        self.open()

    def open(self, *, roles=(), memory=None):
        self.store = TestStorage(self.path)
        self.addCleanup(self.store.close)
        self.sessions = create_team_service(
            self.store, self.model, memory=memory or self.policy, members=roles,
        )

    async def reset(self, **kwargs):
        await self.sessions.shutdown()
        self.store.close()
        self.open(**kwargs)

    async def asyncTearDown(self):
        await self.sessions.shutdown()

    async def run_job(self, job_id):
        await self.sessions.runtime.run(self.store.claim_job(job_id))
        job = self.store.get_job(job_id)
        self.assertIn(job.status, {"succeeded", "waiting_approval"}, job.last_error)
        return job

    async def ask(self, room, mode="react", text="Proceed"):
        request = await self.sessions.submit(room, text, mode=mode)
        return await self.run_job(request.job_id)

    async def assign(self, name, room=None):
        room = room or self.one
        request = self.store.enqueue_message(room, "leader-only-phrase", None)
        leader = self.store.claim_job(request.job_id)
        self.store.send_mail(leader, member_key(room, name), "Leader", "Read", f"assign:{name}")
        self.store.finish_job(leader, "succeeded")
        member, = self.store.pending_jobs()
        return await self.run_job(member.job_id)

    async def decide(self, approved=True, room=None):
        room = room or self.one
        card = self.sessions.get(room).pending
        self.assertIsNotNone(card)
        respond = self.sessions.interactions.approve if approved else self.sessions.interactions.reject
        request = await respond(room, card.reply_id, tool_call_id=card.tool_call_id)
        return await self.run_job(request.job_id)

    def seed(self, content, room="seed", *, key="format"):
        job = self.store.enqueue_message(conversation_key("alice", room), "test", None)
        running = self.store.claim_job(job.job_id)
        memory = MemoryService(self.store.memories, self.policy).bind(running, "leader")
        result = memory.remember(content, key=key, scope="user")
        self.store.finish_job(running, "succeeded")
        return result["memory_id"]

    async def test_approved_change_survives_restart_and_is_hidden_from_tool_logs(self):
        content = "Use condensed headings"
        self.model.call("remember", content=content, key="headings", scope="user")
        request = await self.ask(self.one)
        card = self.sessions.get(self.one).pending
        self.assertIn(content, card.plans[0])
        self.assertFalse(self.store.memories.candidates("alice", "leader"))
        self.assertEqual(len(self.model.rounds), 1)  # 不再向独立审批摘要模型发送正文。
        await self.reset()
        self.assertEqual(self.sessions.get(self.one).pending, card)
        await self.decide()
        item, = self.store.memories.candidates("alice", "leader")
        self.assertEqual(item.content, content)
        self.assertNotIn(content, str(self.sessions.tasks.history(self.one, request.root_job_id)))
        receipt, = self.store.interactions.for_job(request.job_id)
        self.assertTrue(receipt.effect_committed)
        self.assertNotIn(content, receipt.effect_output)
        self.assertEqual(json.loads(receipt.effect_output)["memory_id"], item.memory_id)
        self.model.call("recall", query="condensed headings")
        self.model.call("list_memories", limit=2)
        lookup = await self.ask(self.two)
        for name in MEMORY_READ_TOOLS:
            data = json.loads(_result_text(self.model.results[name]))
            self.assertEqual(data[0]["content"], content)
        history = str(self.sessions.tasks.history(self.two, lookup.root_job_id))
        self.assertNotIn("condensed headings", history)
        self.assertFalse(self.store.artifacts.for_session(self.two).visible())
        self.model.call("forget", memory_id=item.memory_id)
        await self.ask(self.two)
        self.assertIn(content, self.sessions.get(self.two).pending.plans[0])
        await self.decide(room=self.two)
        self.assertFalse(self.store.memories.candidates("alice", "leader"))

    async def test_rejection_and_changed_target_do_not_allow_writing(self):
        item = self.seed("old")
        self.model.call("remember", content="new", key="format", scope="user")
        await self.ask(self.one)
        await self.decide(False)
        self.assertEqual(self.store.memories.find("alice", "leader", item).content, "old")
        self.model.call("forget", memory_id=item)
        await self.ask(self.one)
        self.seed("corrected", room="correction")
        done = await self.decide()
        self.assertEqual(self.model.results["forget"].state, ToolResultState.ERROR)
        self.assertFalse(self.store.interactions.by_turn(done.turn_id).effect_committed)
        self.assertEqual(self.store.memories.find("alice", "leader", item).content, "corrected")

    async def test_auto_react_budget_current_user_and_snapshot_isolation(self):
        content = "Prefer short tables"
        self.seed(content)
        self.model.decisions = [{"mode": "react"}]
        await self.ask(self.two, mode="auto")
        self.assertIn(content, str(self.model.inputs[0]))
        names, text = self.model.rounds[-1]
        self.assertIn(content, text)
        self.assertTrue(names.issuperset(MEMORY_TOOLS))
        self.assertNotIn(content, self.store.load(self.two).model_dump_json())
        await self.ask(conversation_key("bob", "two"))
        self.assertNotIn(content, self.model.rounds[-1][1])
        await self.reset(memory=Memory(auto_extract=False, token_budget=1, enable_tools=False))
        await self.ask(self.one)
        names, text = self.model.rounds[-1]
        self.assertFalse(names.intersection(MEMORY_TOOLS))
        self.assertNotIn(content, text)

    async def test_plan_decisions_can_read_but_not_write(self):
        self.seed("Prefer short tables")
        reader = MemberRegistration(AgentRole("editor", "Editor", self.prompt), lambda *_: ())
        await self.reset(roles=(reader,))
        self.model.decisions = [
            {"action": "recall", "arguments": {"query": "tables", "limit": 2}},
            {"action": "create", "steps": [{
                "id": "s1", "title": "Check", "agent": "Editor", "instruction": "Inspect",
                "depends_on": [], "review_required": True,
            }]},
            {"action": "list_memories", "arguments": {}},
            {"action": "accept"},
        ]
        self.model.reply("Reviewed")
        await self.ask(self.one, mode="plan")
        async with asyncio.timeout(5):
            for _ in range(3):
                job, = self.store.pending_jobs()
                await self.run_job(job.job_id)
        self.assertFalse(self.sessions.get(self.one).busy)
        self.assertEqual(len(self.model.actions), 4)
        self.assertFalse(self.model.decisions)
        for actions in self.model.actions:
            self.assertEqual(actions.intersection(MEMORY_TOOLS), MEMORY_READ_TOOLS)
        for messages in self.model.inputs:
            self.assertIn("Prefer short tables", str(messages))
        names, text = self.model.rounds[-1]
        self.assertEqual(names, MEMORY_READ_TOOLS)
        self.assertIn("Prefer short tables", text)

    async def test_expert_sees_only_own_and_shared_memory_and_cannot_write_shared(self):
        self.seed("Shared preference")
        reader = MemberRegistration(AgentRole("editor", "Editor", self.prompt), lambda *_: ())
        await self.reset(roles=(reader,))
        self.model.call("remember", content="private habit", key="habit", scope="user")
        self.model.call("remember", content="private habit", key="habit", scope="agent")
        self.model.reply("Delivered")
        await self.assign("Editor")
        names, text = self.model.rounds[0]
        self.assertIn(ASK_REQUESTER_TOOL, names)
        self.assertIn("Shared preference", text)
        self.assertNotIn("leader-only-phrase", text)
        self.assertEqual(self.model.results["remember"].state, ToolResultState.DENIED)
        self.assertIn("editor", self.sessions.get(self.one).pending.plans[0])
        await self.decide()
        report, = self.store.pending_jobs()
        self.assertIsNone(report.payload["report"].get("outcome"))
        self.assertEqual(len(self.store.memories.candidates("alice", "editor")), 2)
        self.assertEqual(len(self.store.memories.candidates("alice", "leader")), 1)
        self.store.finish_job(self.store.claim_job(report.job_id), "succeeded")
        renamed = MemberRegistration(AgentRole("editor", "Reviewer", self.prompt), lambda *_: ())
        await self.reset(roles=(renamed,))
        self.model.reply("Done")
        await self.assign("Reviewer", self.two)
        self.assertIn("private habit", self.model.rounds[-1][1])

    async def test_memory_approval_is_not_business_evidence(self):
        calls = []

        def publish() -> str:
            """Publish the draft."""
            calls.append("sent")
            return "ok"

        ask = PermissionDecision(behavior=PermissionBehavior.ASK, message="Publish?")
        role = MemberRegistration(
            AgentRole("editor", "Editor", self.prompt), lambda *_: [FunctionTool(publish, permission=ask)],
            approval_tools=frozenset({"publish"}),
        )
        await self.reset(roles=(role,))
        self.model.call("remember", content="New preference")
        self.model.call("publish")
        self.model.reply("Published")
        await self.assign("Editor")
        await self.decide(False)
        self.assertIn("publish", self.sessions.get(self.one).pending.plans[0])
        await self.decide(True)
        self.assertEqual(calls, ["sent"])
        report, = self.store.pending_jobs()
        self.assertEqual(report.payload["report"]["outcome"]["state"], "succeeded")
        self.assertFalse(report.payload["report"]["outcomes"])
        self.assertFalse(self.store.memories.candidates("alice", "editor"))

    async def test_malformed_and_sensitive_requests_do_not_create_approval(self):
        self.model.call("remember", content="password=private-value")
        self.model.call("remember", content="other", user_id="another-user")
        request = await self.ask(self.one)
        self.assertEqual(request.status, "succeeded")
        self.assertFalse(self.store.interactions.for_job(request.job_id))
        self.assertFalse(self.store.memories.candidates("alice", "leader"))
        self.assertNotIn("private-value", str(self.sessions.tasks.history(self.one, request.root_job_id)))
