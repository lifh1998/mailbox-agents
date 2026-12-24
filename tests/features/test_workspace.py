"""大工具结果的按需读取、显式授权和沙箱隔离。"""

import asyncio
import json
import os
import re
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from agentscope.model import StructuredResponse
from agentscope.tool import FunctionTool

from core import AgentRole, Finding, MemberRegistration, TeamApp
from core.adapters.sandbox import WasiSandbox
from core.features.assistance.models import ASK_REQUESTER_TOOL
from core.features.orchestration.react import LeaderPlan
from core.features.workspace.results import RESULT_TOOLS
from core.features.workspace.sandbox import SandboxError, SandboxResult
from tests.support.model import ScriptedModel, _result_text, call_tools, text_response, tool_call
from tests.support.postgres import TestStorage


class ArtifactCommitTests(IsolatedAsyncioTestCase):
    async def test_lost_commit_acknowledgement_keeps_published_file(self):
        directory = self.enterContext(TemporaryDirectory())
        db = self.enterContext(closing(TestStorage(Path(directory) / "uncertain")))
        job = db.claim_job(db.enqueue_message("user", "question", None).job_id)
        store = db.artifacts
        publish = store._publish

        def lost_ack(*args):
            publish(*args)
            raise ConnectionError("commit response lost")

        with patch.object(store, "_publish", side_effect=lost_ack), self.assertRaises(ConnectionError):
            await store.save(job, "reply", "call", "lookup", "receipt")
        # 幂等重试会先校验旧登记的文件，不能只留下元数据。
        restored = await store.save(job, "reply", "call", "lookup", "receipt")
        self.assertEqual(await store.evidence(job, restored.result_id, "reply", "call", "lookup"), "receipt")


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


def completed(stdout=b"", stderr=b""):
    return SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=0, trapped=None, truncated=())


class SandboxContractTests(IsolatedAsyncioTestCase):
    async def test_limits_are_enforced_before_call_and_inputs_are_not_code(self):
        backend = WasiSandbox(input_bytes=128)
        guest = SimpleNamespace(run_async=AsyncMock(return_value=completed()))
        with patch.dict(sys.modules, {"wasi_python": guest}), patch.object(backend, "available", return_value=True):
            for code, inputs in [("", {}), ("x" * 32769, {}), ("pass", {"a": "中" * 60}), ("pass", {"x": 1})]:
                with self.subTest(inputs=inputs), self.assertRaises(SandboxError):
                    await backend.run(code, inputs)
            guest.run_async.assert_not_called()
            payload = {"source": "print('untrusted-data')"}
            await backend.run("print(inputs)", payload)
            args, kwargs = guest.run_async.call_args
            self.assertNotIn("untrusted-data", args[0][1])
            self.assertEqual(json.loads(kwargs["stdin"]), payload)
            self.assertFalse(any(kwargs[name] for name in ("root", "grants", "mounts", "host", "tools", "env")))


@skipUnless(WasiSandbox.available(), "Install requirements-sandbox.txt to test WASI")
class WasiSandboxTests(IsolatedAsyncioTestCase):
    async def test_guest_only_observes_authorized_inputs_and_is_fresh(self):
        runner = WasiSandbox()
        source = """
import json, os, sys
rows = json.loads(inputs['orders'])
emit([sys.platform, os.environ.get("MAILBOX_TEST_SENTINEL"), os.path.exists(inputs['path']), sum(rows)])
print('统计完成')
"""
        with patch.dict(os.environ, MAILBOX_TEST_SENTINEL="private"):
            result = await runner.run(source, {"orders": "[1,2,3]", "path": __file__})
        self.assertEqual(json.loads(result.output), ["wasi", None, False, 6])
        self.assertEqual(result.stdout, "统计完成\n")
        self.assertEqual(await runner.run("print('rows' in globals()); emit('报告')", {}),
                         SandboxResult("False\n", "报告"))
