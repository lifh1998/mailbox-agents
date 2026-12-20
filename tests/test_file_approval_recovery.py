"""模拟文件操作已提交、AgentScope 尚未保存工具输出时进程退出。"""

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from agentscope.message import ToolCallState
from agentscope.state import AgentState

from core import Workspace, create_team_service
from core.adapters.sqlite import SQLiteStorage
from core.agents.state import tag_reply
from core.agents.tools.workspace import WorkspaceTools
from core.agents.workspace import PIN_FILE, SHARE_FILE, Invocation, WorkspaceSession
from core.domain.artifacts import ArtifactScope
from core.domain.jobs import JobConflict
from tests.model_fixtures import ScriptedModel, _result_text, text_response, tool_call


class FileApprovalRecoveryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "files.db"

    async def approved_action(self, store, name):
        job = store.claim_job(store.enqueue_message("one", "Manage file", None).job_id)
        file = await store.artifacts.save(job, "first", "create", "write_file", "private")
        args = {"scope": "user"} if name == SHARE_FILE else {"pinned": True}
        call = tool_call(name, result_id=file.result_id, **args)
        call.state = ToolCallState.ASKING
        state = AgentState(session_id="one", reply_id="reply")
        state.append_context("Leader", [call])
        tag_reply(state, job)
        store.finish_job(job, "waiting_approval", state)
        decision = store.enqueue_decision("one", state.reply_id, True, None, tool_call_id=call.id)
        return store.claim_job(decision.job_id), file, call

    async def check_recovery(self, name):
        with closing(SQLiteStorage(self.path)) as store:
            job, file, call = await self.approved_action(store, name)
            tools = WorkspaceTools(WorkspaceSession(Workspace(), store.artifacts, job), store)
            tool = next(t for t in tools.build(analysis_only=False) if t.name == name)
            token = tools._invocation.set(Invocation(job.reply_id, call.id, name, call.input))
            try:
                result = await tool.call(**json.loads(call.input))
            finally:
                tools._invocation.reset(token)
            record = store.interactions.by_turn(job.turn_id)
            self.assertTrue(record.effect_committed)
            self.assertEqual(result.content[0].text, record.effect_output)
            self.assertFalse(record.effect_started)
            self.assertEqual(json.loads(record.effect_output)["result_id"], file.result_id)
            self.assertTrue(store.load("one").has_awaiting_tool_calls())
            again = Mock()
            with self.assertRaises(JobConflict):
                store.commit_approval(job, record.pause, again)
            again.assert_not_called()

        outputs = []

        def respond(messages, tools):
            outputs.extend(_result_text(block) for m in messages for block in m.get_content_blocks("tool_result")
                           if block.id == call.id)
            return text_response("Operation confirmed.")

        with closing(SQLiteStorage(self.path)) as store:
            store.recover_jobs(now=time() + 60)
            service = create_team_service(store, ScriptedModel(respond), workspace=Workspace())
            try:
                with patch.object(store, "commit_approval") as commit:
                    await service.runtime.run(store.claim_job(job.job_id))
                commit.assert_not_called()
                self.assertEqual(store.get_job(job.root_job_id).status, "succeeded")
                self.assertEqual(outputs, [record.effect_output])
                self.assertIsNone(service.get("one").pending)
                self.assertEqual(service.get("one").messages[-1].text, "Operation confirmed.")
                self.assertEqual(bool(store.artifacts.for_session("two").visible()), name == SHARE_FILE)
                self.assertEqual(store.artifacts.get(job, file.result_id).pinned, name == PIN_FILE)
            finally:
                await service.shutdown()

    async def test_share_receipt_survives_before_checkpoint(self):
        await self.check_recovery(SHARE_FILE)

    async def test_pin_receipt_survives_before_checkpoint(self):
        await self.check_recovery(PIN_FILE)

    async def test_mismatch_and_failure_roll_back_effect_and_visibility(self):
        with closing(SQLiteStorage(self.path)) as store:
            job, file, _ = await self.approved_action(store, SHARE_FILE)
            pause = store.interactions.by_turn(job.turn_id).pause
            apply = Mock()
            with self.assertRaises(JobConflict):
                store.commit_approval(job, replace(pause, arguments="{}"), apply)
            apply.assert_not_called()

            def fail_after_update():
                store.artifacts.share(job, file.result_id, ArtifactScope.USER)
                raise RuntimeError("rollback")

            with self.assertRaisesRegex(RuntimeError, "rollback"):
                store.commit_approval(job, pause, fail_after_update)
            self.assertFalse(store.artifacts.for_session("two").visible())
            self.assertFalse(store.interactions.by_turn(job.turn_id).effect_committed)
            self.assertFalse(store.get_job(job.job_id).effect_committed)

    async def test_legacy_external_start_without_receipt_does_not_retry(self):
        with closing(SQLiteStorage(self.path)) as store:
            job, _, _ = await self.approved_action(store, SHARE_FILE)
            self.assertTrue(store.begin_external(job))
            store.recover_jobs(now=time() + 60)
            service = create_team_service(store, ScriptedModel(Mock()), workspace=Workspace())
            try:
                await service.runtime.run(store.claim_job(job.job_id))
                self.assertEqual(store.get_job(job.job_id).status, "interrupted")
                self.assertFalse(store.artifacts.for_session("two").visible())
            finally:
                await service.shutdown()
