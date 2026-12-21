"""通过真实会话入口读取工作空间。仅用临时 PostgreSQL 和本地结果文件。"""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

from agentscope.state import AgentState
from fastapi.testclient import TestClient

from api import create_app
from config import RuntimeSettings
from core.domain.artifacts import ArtifactKind, ArtifactScope
from core.domain.identity import conversation_key, member_key
from tests.model_fixtures import ScriptedModel
from tests.support.postgres import TestStorage, test_factory as storage_for

ROOM = "/api/sessions/common/workspace"
OTHER = "/api/sessions/other/workspace"
ALICE = {"user_id": "alice"}
BOB = {"user_id": "bob"}


class WorkspaceApiTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        db = Path(temp) / "api.db"
        self.path = db
        # 先由真实执行任务准备数据，再用另一个连接打开 HTTP 应用。
        with closing(TestStorage(db)) as store:
            asyncio.run(self.seed(store))
        model = ScriptedModel(lambda *_: self.fail("只读文件接口不应调用模型"))
        model.client = SimpleNamespace(close=AsyncMock())
        self.enterContext(patch("bootstrap.resources.build_model", return_value=model))
        app = create_app(storage_factory=storage_for(db), settings=RuntimeSettings())
        self.client = self.enterContext(TestClient(app))

    async def seed(self, store):
        room = conversation_key("alice", "common")
        root = store.enqueue_message(room, "Collect", None)
        leader = store.claim_job(root.job_id)
        save = store.artifacts.save
        self.content = "工单号,数量\nWO-2401,10\n"
        self.report = await save(
            leader, "reply", "summary", "analyse", self.content,
            scope=ArtifactScope.USER, kind=ArtifactKind.DELIVERABLE, name="库存 汇总.csv",
        )
        self.owned = await save(leader, "reply", "own", "lookup", '{"note":"Leader","token":"example-value"}')
        self.evidence = await save(leader, "reply", "audit", "submit", "Internal", kind=ArtifactKind.EVIDENCE)
        store.send_mail(leader, member_key(room, "Reader"), "Leader", "Read", "assign")
        store.finish_job(leader, "succeeded")
        worker = store.claim_job(store.pending_jobs()[0].job_id)
        self.private = await save(worker, "read", "private", "query", "Private")
        self.session = await save(worker, "read", "team", "query", "Shared", scope=ArtifactScope.SESSION)
        self.attachment = await save(worker, "read", "attachment", "query", "Transferred")
        store.send_mail(worker, room, "Reader", "Done", "report:x", final_delivery=True,
                        attachments=[self.attachment.result_id])
        store.finish_job(worker, "succeeded")
        receiver = store.claim_job(store.pending_jobs()[0].job_id)
        mail = store.unread_mail(receiver)
        store.bind_input(receiver, AgentState(session_id=room), [seq for seq, _ in mail])
        store.finish_job(receiver, "succeeded")

    def test_list_matches_leader_permissions_and_usage_belongs_to_user(self):
        page = self.client.get(ROOM, params=ALICE)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        data = page.json()
        self.assertCountEqual([item["result_id"] for item in data["files"]], [
            self.report.result_id, self.owned.result_id, self.session.result_id, self.attachment.result_id,
        ])
        self.assertNotIn(self.private.result_id, page.text)
        self.assertNotIn(self.evidence.result_id, page.text)
        self.assertNotIn("Transferred", page.text)
        self.assertNotIn("example-value", page.text)
        self.assertNotIn("job_id", page.text)
        self.assertNotIn("actor_session_key", page.text)
        usage = data["usage"]
        self.assertGreater(usage["max_bytes"], usage["used_bytes"])
        self.assertEqual(usage["protected_bytes"], self.report.size_bytes)
        self.assertEqual(usage["used_bytes"], sum(item.size_bytes for item in (
            self.report, self.owned, self.private, self.session, self.attachment,
        )))
        second = self.client.get(OTHER, params=ALICE).json()
        self.assertEqual(second["usage"], usage)
        self.assertEqual([item["result_id"] for item in second["files"]], [self.report.result_id])
        for params in (BOB, {}):
            empty = self.client.get(ROOM, params=params).json()
            self.assertEqual(empty["files"], [])
            self.assertEqual(empty["usage"]["used_bytes"], 0)

    def test_download_utf8_attachment_without_backend_paths(self):
        for base in (ROOM, OTHER):
            result = self.client.get(f"{base}/{self.report.result_id}", params=ALICE)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.content, self.content.encode("utf-8"))
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertEqual(result.headers["x-content-type-options"], "nosniff")
            disposition = result.headers["content-disposition"]
            self.assertTrue(disposition.startswith("attachment"))
            self.assertIn(self.report.name, unquote(disposition))
            self.assertNotIn(".artifacts", disposition)
            self.assertNotIn(self.report.result_id, disposition)
        shared = self.client.get(f"{ROOM}/{self.attachment.result_id}", params=ALICE)
        self.assertEqual(shared.text, "Transferred")
        disclosed = self.client.get(f"{ROOM}/{self.owned.result_id}", params=ALICE)
        self.assertEqual(json.loads(disclosed.content), {"note": "Leader", "token": "***"})

    def test_missing_expired_and_unauthorized_are_indistinguishable(self):
        def denied(base, ref, owner):
            response = self.client.get(f"{base}/{ref}", params=owner)
            self.assertEqual(response.status_code, 404, response.text)
            return response.json()

        missing = denied(ROOM, "res_" + "0" * 32, ALICE)
        self.assertEqual(denied(ROOM, self.report.result_id, BOB), missing)
        self.assertEqual(denied(OTHER, self.session.result_id, ALICE), missing)
        self.assertEqual(denied(ROOM, self.private.result_id, ALICE), missing)
        self.assertEqual(denied(ROOM, self.evidence.result_id, ALICE), missing)
        with patch("core.adapters.postgres.artifacts.time", return_value=self.owned.expires_at + 5):
            self.assertEqual(denied(ROOM, self.owned.result_id, ALICE), missing)
        with patch("core.adapters.artifacts.LocalArtifactBackend.read", side_effect=FileNotFoundError):
            self.assertEqual(denied(ROOM, self.report.result_id, ALICE), missing)

    def test_page_cursor_and_bad_paging_inputs(self):
        page = self.client.get(ROOM, params=ALICE).json()
        first = self.client.get(ROOM, params={**ALICE, "limit": 2}).json()
        self.assertEqual(first["next_offset"], 2)
        second = self.client.get(ROOM, params={**ALICE, "limit": 2, "offset": first["next_offset"]}).json()
        self.assertIsNone(second["next_offset"])
        self.assertEqual(first["files"] + second["files"], page["files"])
        for query in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"offset": 2**63}):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(ROOM, params={**ALICE, **query}).status_code, 422)

    def test_largest_page_still_returns_the_final_cursor(self):
        async def make_files(store):
            task = store.enqueue_message(conversation_key("bob", "common"), "Archive", None)
            leader = store.claim_job(task.job_id)
            for index in range(101):
                await store.artifacts.save(leader, "reply", str(index), "lookup", f"result-{index}")
            store.finish_job(leader, "succeeded")

        with closing(TestStorage(self.path)) as store:
            asyncio.run(make_files(store))
        first = self.client.get(ROOM, params={**BOB, "limit": 100}).json()
        self.assertEqual(len(first["files"]), 100)
        self.assertEqual(first["next_offset"], 100)
        last = self.client.get(ROOM, params={**BOB, "limit": 100, "offset": first["next_offset"]}).json()
        self.assertIsNone(last["next_offset"])
        self.assertEqual(len(last["files"]), 1)
        self.assertEqual(len({f["result_id"] for f in first["files"] + last["files"]}), 101)
