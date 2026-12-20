"""真实 AgentScope 执行链中的文件工具、审批与隔离计算。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.message import ToolCallBlock, ToolResultState

from bootstrap.resources import _workspace
from config import RuntimeSettings, SandboxSettings
from core import TeamApp, Workspace
from core.adapters.sandbox import WasiSandbox
from core.adapters.sqlite import SQLiteStorage
from core.agents.tools.workspace import WorkspaceTools
from core.agents.workspace import Invocation, WorkspaceSession
from core.domain.artifacts import ArtifactError, ArtifactKind, ArtifactQuota, ArtifactScope
from core.domain.identity import conversation_key
from core.ports.sandbox import Sandbox, SandboxResult
from tests.model_fixtures import ScriptedModel, _result_text, call_tools, text_response, tool_call


class RecordingSandbox(Sandbox):
    def __init__(self):
        self.calls = []

    async def run(self, code, inputs):
        self.calls.append((code, inputs))
        return SandboxResult('{"token":["credentials"]}', '{"total":3}')


class WorkspaceToolTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "app.db"
        self.backend = RecordingSandbox()
        self.workspace = Workspace(sandbox=self.backend)
        self.room = conversation_key("alice", "one")

    def test_backend_selection_never_falls_back_to_host_python(self):
        with patch.object(WasiSandbox, "available", return_value=False):
            self.assertIsNone(_workspace(SandboxSettings()).sandbox)
            with self.assertRaisesRegex(RuntimeError, "沙箱"):
                _workspace(SandboxSettings(backend="wasi"))
        with patch.dict("os.environ", {
            "TEAM_SANDBOX": "off", "TEAM_USER_QUOTA_BYTES": "1000",
            "TEAM_QUOTA_HIGH": "0.8", "TEAM_QUOTA_LOW": "0.6",
        }):
            settings = RuntimeSettings.from_env()
            self.assertIsNone(_workspace(settings.sandbox).sandbox)
            self.assertEqual(settings.artifacts.quota, ArtifactQuota(1000, .8, .6))

    async def test_task_input_constrains_outputs_and_untrusted_aliases_never_run(self):
        with closing(SQLiteStorage(self.path)) as store:
            job = store.claim_job(store.enqueue_message(self.room, "calculate", None).job_id)
            files = WorkspaceSession(self.workspace, store.artifacts, job)
            source = await files.create(
                Invocation("reply", "first", "write_file", "{}"), "input.json", '{"token":"private","x":1}', "task",
            )
            args = Invocation("reply", "second", "execute_python", "{}")
            for inputs, scope in (({"../a": source.result_id}, "agent"), ({"data": "missing"}, "agent"),
                                  ({"data": source.result_id}, "user"), ([], "task")):
                with self.assertRaises(ArtifactError):
                    await files.execute(args, "print(42)", inputs, "out.json", scope)
            self.assertEqual(self.backend.calls, [])
            answer = await files.execute(args, "print(42)", {"data": source.result_id}, "out.json", "agent")
            self.assertNotIn("private", str(self.backend.calls))
            self.assertNotIn("credentials", answer["stdout"])
            result = store.artifacts.get(job, answer["file"]["result_id"])
            self.assertEqual((result.scope, result.sources), (ArtifactScope.TASK, (source.result_id,)))
            with self.assertRaises(ArtifactError):
                store.artifacts.share(job, result.result_id, ArtifactScope.USER)
            store.finish_job(job, "succeeded")
            self.assertFalse(store.artifacts.visible(job))

    async def test_quota_failure_is_explicit_and_preserves_existing_files(self):
        with closing(SQLiteStorage(self.path, artifact_quota=ArtifactQuota(8))) as store:
            job = store.claim_job(store.enqueue_message(self.room, "write", None).job_id)
            saved = await store.artifacts.save(job, "r", "c", "read", "12345678")
            session = WorkspaceSession(self.workspace, store.artifacts, job)
            action = WorkspaceTools(session, store)
            tools = {t.name: t for t in action.build(analysis_only=False)}
            key = action._invocation.set(Invocation("r", "c2", "write_file", "{}"))
            try:
                error = await tools["write_file"].call(name="extra.txt", content="too much")
            finally:
                action._invocation.reset(key)
            self.assertEqual(error.state, ToolResultState.ERROR)
            self.assertEqual(json.loads(error.content[0].text)["code"], "quota_exceeded")
            self.assertEqual(store.artifacts.read(job, saved.result_id), "12345678")

    async def exercise(self, approve):
        private = "private-body"
        script = "print('unique-code')"

        def respond(messages, tools):
            if not tools:
                return text_response('{"title":"确认文件操作？","summary":"请核查共享范围。"}')
            outputs = {b.name: _result_text(b) for m in messages for b in m.get_content_blocks("tool_result")}
            if "write_file" not in outputs:
                return call_tools(ToolCallBlock(
                    id="create", name="write_file", input=json.dumps({"name": "source.txt", "content": private}),
                ))
            if "execute_python" not in outputs:
                ref = json.loads(outputs["write_file"])["result_id"]
                return call_tools(tool_call("execute_python", code=script, files={"data": ref}))
            ref = json.loads(outputs["execute_python"])["file"]["result_id"]
            if "share_file" not in outputs:
                return call_tools(tool_call("share_file", result_id=ref, scope="user", deliverable=True))
            if approve and "pin_file" not in outputs:
                return call_tools(tool_call("pin_file", result_id=ref, pinned=True))
            return text_response("Done")

        app = TeamApp(workspace=self.workspace)
        with closing(SQLiteStorage(self.path)) as store:
            async with app.open(store, ScriptedModel(respond)) as team, asyncio.timeout(15):
                request = await team.sessions.submit(self.room, "Calculate")
                while not (card := team.sessions.get(self.room).pending):
                    await asyncio.sleep(.01)
                self.assertIn("analysis.json", card.plans[0])
                self.assertIn("全部会话", card.plans[0])
                self.assertFalse(store.artifacts.for_session(conversation_key("alice", "two")).visible())
            # 重启后从同一张卡片继续，不能重复执行 Python。
        with closing(SQLiteStorage(self.path)) as store:
            async with app.open(store, ScriptedModel(respond)) as team, asyncio.timeout(15):
                card = team.sessions.get(self.room).pending
                decide = team.interactions.approve if approve else team.interactions.reject
                await decide(self.room, card.reply_id, tool_call_id=card.tool_call_id)
                while (view := team.sessions.get(self.room)).busy:
                    if view.pending:
                        self.assertTrue(approve)
                        self.assertIn("收藏", view.pending.plans[0])
                        await decide(self.room, view.pending.reply_id, tool_call_id=view.pending.tool_call_id)
                    await asyncio.sleep(.01)
                self.assertEqual(view.jobs[0].status, "succeeded", view.jobs[0])
                decisions = store.interactions.for_job(request.job_id)
                self.assertEqual([d.pause.name for d in decisions],
                                 ["share_file", "pin_file"] if approve else ["share_file"])
                for decision in decisions:
                    self.assertFalse(decision.effect_started)
                    self.assertEqual(decision.effect_committed, approve)
                    self.assertEqual(decision.effect_output is not None, approve)
                history = str(team.tasks.history(self.room, request.root_job_id))
                for word in (private, "unique-code", "credentials"):
                    self.assertNotIn(word, history)
                self.assertEqual(self.backend.calls, [(script, {"data": private})])
                self.assertFalse(store.artifacts.for_session(conversation_key("bob", "one")).visible())
                reader = store.artifacts.for_session(conversation_key("alice", "two"))
                self.assertEqual(len(reader.visible()), int(approve))
                if approve:
                    file, = reader.visible()
                    self.assertTrue(file.pinned)
                    self.assertEqual(file.kind, ArtifactKind.DELIVERABLE)
                    self.assertEqual(json.loads(await reader.aread(file.result_id)), {"total": 3})

    async def test_sharing_and_pinning_each_require_a_new_decision(self):
        await self.exercise(True)

    async def test_rejected_file_remains_private(self):
        await self.exercise(False)
