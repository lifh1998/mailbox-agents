"""真实 AgentScope 轮次和隔离数据库，从工具输出到跨轮统计。"""

import asyncio
import json
import re
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from agentscope.message import TextBlock, ToolResultState
from agentscope.model import StructuredResponse
from agentscope.tool import FunctionTool, ToolChunk, ToolResponse

from bootstrap.resources import _storage
from config import ArtifactSettings, RuntimeSettings
from core import AgentRole, Finding, MemberRegistration, TeamApp
from core.agents.artifacts import ArtifactMiddleware
from core.agents.mailbox import ASK_REQUESTER_TOOL
from core.agents.tools.results import RESULT_REF, RESULT_TOOLS, result_tools
from core.domain.artifacts import ArtifactKind, ArtifactQuota
from core.domain.outcomes import CONFIRMED_FAILURE
from core.team.strategies.react import LeaderPlan
from tests.model_fixtures import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage, schema_for, test_dsn as pg_dsn


class SnapshotModel(ScriptedModel):
    def __init__(self, *, follow_up=False, share=True, target=None):
        super().__init__(self.answer)
        self.follow_up = follow_up
        self.share = share
        self.target = target
        self.tools_seen = []
        self.pages = []
        self.lookup_id = None

    async def generate_structured_output(self, messages, structured_model, **kwargs):
        if structured_model is LeaderPlan:
            if self.follow_up:
                return StructuredResponse(content={"action": "direct"})
            work = dict(to="Reader", brief="Find the last work order", target=self.target)
            return StructuredResponse(content={"action": "delegate", "assignments": [work]})
        return await super().generate_structured_output(messages, structured_model, **kwargs)

    def answer(self, messages, tools):
        names = {tool["function"]["name"] for tool in tools}
        self.tools_seen.append(names)
        results = {b.name: _result_text(b) for m in messages for b in m.get_content_blocks("tool_result")}
        if ASK_REQUESTER_TOOL in names:
            if "lookup" not in results:
                call = tool_call("lookup")
                self.lookup_id = call.id
                return call_tools(call)
            preview = json.loads(results["lookup"])
            ref = preview["result_id"]
            if "read_result" not in results:
                return call_tools(tool_call("read_result", result_id=ref, offset=10000, limit=1))
            self.pages.append(json.loads(results["read_result"]))
            return text_response(json.dumps({
                "content": "Checked orders", "status": "completed", "attachments": [ref] if self.share else [],
            }))
        if "query_result" in results:
            page = json.loads(results["query_result"])
            self.pages.append(page)
            return text_response(str(page["rows"][0]["max_days"]))
        if "query_result" in names:
            ref = re.search(r"res_[0-9a-f]{32}", messages[0].get_text_content())[0]
            return call_tools(tool_call("query_result", result_id=ref, metrics=[{"function": "max", "field": "days"}]))
        return text_response("No attachments")


class ArtifactRuntimeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "run.db"
        prompt = self.db.with_suffix(".md")
        prompt.write_text("---\ndescription: Review orders\n---\nCheck orders.", encoding="utf-8")
        self.role = AgentRole("reader", "Reader", prompt)
        self.calls = 0
        self.data = json.dumps(
            [{"order": f"WO-{i}", "days": i % 9} for i in range(10000)]
            + [{"order": "TAIL-MARKER", "days": 45, "token": "private-token"}],
        )

    def lookup(self) -> str:
        """Get all work orders."""
        self.calls += 1
        return self.data

    async def exercise(self, model, *, verify=None, session="room"):
        member = MemberRegistration(
            self.role, lambda *_: [FunctionTool(self.lookup, is_read_only=True)], verify=verify,
        )
        with closing(TestStorage(self.db)) as store:
            async with TeamApp(members=(member,)).open(store, model) as team, asyncio.timeout(12):
                task = await team.sessions.submit(session, "Review orders")
                while (view := team.sessions.get(session)).busy:
                    await asyncio.sleep(.01)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0])
                events = team.tasks.history(session, task.root_job_id)
                return view.messages[-1].text, events, store.load(session)

    async def test_tail_is_queryable_after_restart_without_repeating_source(self):
        model = SnapshotModel()
        answer, events, state = await self.exercise(model)
        self.assertEqual(answer, "45")
        self.assertFalse(model.tools_seen[0] & RESULT_TOOLS)
        self.assertTrue(RESULT_TOOLS <= model.tools_seen[1])
        self.assertEqual(model.pages[0]["rows"], [{"order": "TAIL-MARKER", "days": 45, "token": "***"}])
        event, = [e for e in events if e.kind == "tool_result" and e.name == "lookup"]
        preview = json.loads(event.content.partition("\n")[2])
        self.assertEqual(preview["total_rows"], 10001)
        self.assertTrue(preview["partial"])
        self.assertNotIn("<<<TRUNCATED>>>", event.content)
        self.assertNotIn("private-token", str(events))
        self.assertNotIn("WO-9999", state.model_dump_json())
        self.assertNotIn("WO-9999", str(events))
        again = SnapshotModel(follow_up=True)
        for _ in range(4):
            answer, _, state = await self.exercise(again)
            self.assertEqual(answer, "45")
        self.assertTrue(state.summary)
        self.assertEqual(again.pages[-1]["matched"], 10001)
        self.assertEqual((await self.exercise(SnapshotModel(follow_up=True), session="other"))[0], "No attachments")
        self.assertEqual(self.calls, 1)

    async def test_paging_does_not_replace_original_evidence_or_grant_implicit_access(self):
        observations = []

        def verify(target, observation):
            observations.append(observation)
            return Finding(status="no_change", result="Confirmed")

        model = SnapshotModel(share=False, target={"days": 45})
        answer, events, _ = await self.exercise(model, verify=verify)
        self.assertFalse(model.tools_seen[-1] & RESULT_TOOLS)
        self.assertEqual([(o.name, o.output == self.data) for o in observations], [("lookup", True)])
        self.assertEqual([e.name for e in events if e.kind == "resolve"], [model.lookup_id])
        self.assertNotIn("private-token", answer)

    async def test_configured_directory_and_bounded_tool_pages(self):
        directory = self.db.parent / "storage"
        env = {
            "TEAM_ARTIFACT_DIR": str(directory), "TEAM_ARTIFACT_INLINE_BYTES": "64",
            "TEAM_ARTIFACT_MAX_BYTES": "4096", "TEAM_ARTIFACT_READ_LIMIT": "2",
        }
        with patch.dict("os.environ", env):
            settings = ArtifactSettings.from_env()
        runtime = RuntimeSettings(database_url=pg_dsn(), database_schema=schema_for(self.db), artifacts=settings)
        with closing(_storage(runtime)) as store:
            job = store.claim_job(store.enqueue_message("room", "Read", None).job_id)
            capture = ArtifactMiddleware(store.artifacts, job)
            agent = Mock()
            agent.state.reply_id = "reply"
            agent.context_config.tool_result_limit = 50000
            small = ToolResponse(content=[TextBlock(text="ok")], metadata={"duplicate": self.data, RESULT_REF: "fake"})
            cleaned = await capture._capture(agent, tool_call("lookup"), small)
            self.assertEqual(cleaned.content, small.content)
            self.assertEqual(cleaned.metadata, {})
            self.assertFalse(store.artifacts.visible(job))
            data = '{"token":["private-1","private-2"],"padding":"' + "z" * 80 + '","bad":NaN}'
            original = ToolResponse(
                content=[TextBlock(text=data)], state=ToolResultState.ERROR,
                metadata={"raw": data, CONFIRMED_FAILURE: True},
            )
            saved = await capture._capture(agent, tool_call("lookup"), original)
            ref = saved.metadata[RESULT_REF]
            self.assertEqual(saved.metadata, {CONFIRMED_FAILURE: True, RESULT_REF: ref})
            self.assertNotIn("private-", saved.model_dump_json())
            self.assertEqual(store.artifacts.read(job, ref), data)
            self.assertEqual(len(list(directory.rglob("res_*.txt"))), 1)
            read, query = result_tools(store.artifacts, job)
            page = await read.call(result_id=ref, path="$", limit=100)
            self.assertNotIn("private-", page.content[0].text)
            self.assertEqual((await query.call(result_id=ref)).state, ToolResultState.ERROR)
            exhausted = await read.call(result_id=ref)
            self.assertIn("上限", exhausted.content[0].text)
            self.assertEqual(len(store.artifacts.visible(job)), 1)
            interrupted = original.model_copy(update={"state": ToolResultState.INTERRUPTED})
            short = await capture._capture(agent, tool_call("lookup"), interrupted)
            self.assertEqual(short.state, ToolResultState.INTERRUPTED)
            self.assertNotIn("private-", short.model_dump_json())
            self.assertEqual(len(store.artifacts.visible(job)), 1)

    async def test_approved_large_write_uses_full_receipt_once_after_restart(self):
        writes = []
        receipts = []

        def publish() -> ToolChunk:
            """Publish a report."""
            writes.append("published")
            return ToolChunk(content=[TextBlock(text=self.data)], metadata={"duplicate": self.data})

        def describe(target, state, output):
            receipts.append((state, output == self.data))
            return "Verified write"

        def respond(messages, tools):
            names = {t["function"]["name"] for t in tools}
            if ASK_REQUESTER_TOOL in names:
                if any(b.name == "publish" for m in messages for b in m.get_content_blocks("tool_result")):
                    return text_response("Done")
                return call_tools(tool_call("publish"))
            return text_response("Completed.")

        app = TeamApp(members=(MemberRegistration(
            self.role, lambda *_: [FunctionTool(publish)], approval_tools=frozenset({"publish"}),
            describe_outcome=describe,
        ),))
        model = SnapshotModel(target={"report": "v1"})
        model.respond = respond
        quota = ArtifactQuota(1)
        with closing(TestStorage(self.db, artifact_quota=quota)) as store:
            # 同一身份已有不可回收的交付物，工作空间剩余容量为零。
            owner = store.claim_job(store.enqueue_message("archive", "save", None).job_id)
            original = await store.artifacts.save(owner, "r", "file", "work", "a", kind=ArtifactKind.DELIVERABLE)
            store.finish_job(owner, "succeeded")
            async with app.open(store, model) as team, asyncio.timeout(10):
                root = await team.sessions.submit("room", "Publish the report")
                while not (card := team.sessions.get("room").pending):
                    await asyncio.sleep(.01)
                self.assertFalse(writes)
        with closing(TestStorage(self.db, artifact_quota=quota)) as store:
            async with app.open(store, model) as team, asyncio.timeout(10):
                await team.interactions.approve("room", card.reply_id, tool_call_id=card.tool_call_id)
                while (view := team.sessions.get("room")).busy:
                    await asyncio.sleep(.01)
                self.assertEqual(view.jobs[0].status, "succeeded")
                self.assertEqual(writes, ["published"])
                self.assertEqual(receipts, [("succeeded", True)])
                self.assertNotIn("private-token", str(team.tasks.history("room", root.root_job_id)))
                archive = store.artifacts.for_session("archive")
                self.assertEqual(archive.usage().free_bytes, 0)
                self.assertEqual(await archive.aread(original.result_id), "a")
