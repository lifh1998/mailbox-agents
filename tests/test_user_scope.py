"""演示用户 ID 的边界。用脚本模型验证真实 HTTP 入队、交互和 SSE 订阅。"""

import asyncio
from contextlib import aclosing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from agentscope.tool import FunctionTool
from fastapi.testclient import TestClient
from starlette.requests import Request

from api import create_app
from api.deps import scoped_session
from config import RuntimeSettings
from core import AgentRole, MemberRegistration
from core.adapters.bus.memory import InMemoryConversationBus
from core.agents.mailbox import ASK_TOOL, REPORT_TOOL
from core.domain.identity import DEFAULT_USER_ID, conversation_key, conversation_parts, member_key, public_actor_key
from core.session.events import SessionEvents
from service import SubscriptionService
from tests.model_fixtures import ScriptedModel, call_tools, text_response, tool_call
from tests.support.postgres import test_factory as storage_for

BASE = "/api/sessions/demo"


class IdentityTests(IsolatedAsyncioTestCase):
    def test_round_trip_and_legacy_keys(self):
        self.assertEqual(conversation_key(DEFAULT_USER_ID, "team-001"), "team-001")
        for session in ("a:", "工单 ?", "100%#"):
            key = conversation_key("甲", session)
            self.assertEqual(conversation_parts(key), ("甲", session))
            self.assertNotIn("::", key)
            self.assertEqual(public_actor_key(member_key(key, "Reader")), member_key(session, "Reader"))
            with self.assertRaises(ValueError):
                conversation_key(DEFAULT_USER_ID, key)
        self.assertNotEqual(conversation_key("a", "bc"), conversation_key("ab", "c"))

    def test_all_session_routes_advertise_user_scope(self):
        paths = create_app().openapi()["paths"]
        for path, verbs in paths.items():
            if not path.startswith("/api/sessions/{session_id}"):
                continue
            for method, endpoint in verbs.items():
                with self.subTest(path=path, method=method):
                    params = {item["name"]: item["in"] for item in endpoint["parameters"]}
                    self.assertEqual(params.get("user_id"), "query")
                    self.assertEqual(params.get("session_id"), "path")

    async def test_reconnecting_with_another_users_cursor_only_returns_own_snapshot(self):
        stream = next(r.endpoint for r in create_app().routes if r.path.endswith("/stream"))
        events = SessionEvents("Lead", lambda key: {"owner": conversation_parts(key)[0]}, InMemoryConversationBus)
        self.addAsyncCleanup(events.close)
        source = events.get_bus(conversation_key("alice", "demo"))
        await source.emit("activity", {"note": "only available to alice"})
        request = Request({
            "type": "http", "method": "GET", "query_string": b"user_id=bob",
            "headers": [(b"last-event-id", (source.generation + ":0").encode())],
        })
        key = await scoped_session(request, "demo", "bob")
        response = await stream(key, request, SubscriptionService(events))
        async with aclosing(response.body_iterator) as frames, asyncio.timeout(2):
            first = await anext(frames)
            self.assertIn("event: snapshot", first)
            self.assertIn("bob", first)
            self.assertNotIn("alice", first)


class UserScopeHttpTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "workspace.db"

    @contextmanager
    def client(self, respond, members=()):
        model = ScriptedModel(respond)
        model.client = SimpleNamespace(close=AsyncMock())
        with patch("bootstrap.resources.build_model", return_value=model):
            app = create_app(storage_factory=storage_for(self.db), settings=RuntimeSettings(), members=members)
            with TestClient(app) as client:
                yield client

    def wait_for(self, client, user, condition):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            view = client.get(BASE, params={"user_id": user}).json()
            if condition(view):
                return view
            sleep(0.02)
        self.fail("等待状态超时")

    def test_same_session_and_request_id_have_independent_jobs_and_history(self):
        def respond(messages, tools):
            if any(b.name == "ask_user" for m in messages for b in m.get_content_blocks("tool_result")):
                return text_response("Confirmed")
            return call_tools(tool_call("ask_user", question="Which version?"))

        with self.client(respond) as client:
            sent = {"request_id": "shared", "text": "Alice private draft"}
            accepted = client.post(BASE + "/messages", json={**sent, "user_id": "alice"})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            info = accepted.json()
            self.assertEqual((info["user_id"], info["session_id"]), ("alice", "demo"))
            again = client.post(BASE + "/messages?user_id=alice", json=sent)
            self.assertEqual(again.json(), info)
            first = self.wait_for(client, "alice", lambda v: v["clarification"])
            self.assertFalse(client.get(BASE).json()["busy"])
            entry = client.get(BASE + "/jobs/" + info["job_id"] + "?user_id=alice").json()
            self.assertEqual(entry["actor_session_key"], "demo")
            second = client.post(BASE + "/messages?user_id=bob", json={**sent, "text": "Bob draft"})
            self.assertEqual(second.status_code, 202)
            self.assertNotEqual(second.json()["root_job_id"], info["root_job_id"])
            view = self.wait_for(client, "bob", lambda v: v["clarification"])
            self.assertNotIn("Alice", str(view))
            root = BASE + "/jobs/" + info["root_job_id"]
            self.assertTrue(client.get(root + "/events?user_id=alice").json())
            self.assertEqual(client.get(root + "?user_id=bob").status_code, 404)
            self.assertEqual(client.get(root + "/events?user_id=bob").status_code, 404)
            self.assertEqual(client.post(root + "/cancel?user_id=bob").status_code, 404)
            self.assertEqual(client.get(BASE + "/jobs").json(), [])
            question = first["clarification"]
            answer = {"reply_id": question["reply_id"], "tool_call_id": question["tool_call_id"],
                      "kind": "text", "value": "two"}
            self.assertEqual(client.post(BASE + "/answer?user_id=bob", json=answer).status_code, 409)
            self.assertEqual(client.post(BASE + "/answer?user_id=alice", json=answer).status_code, 202)
            self.wait_for(client, "alice", lambda v: not v["busy"])
        with self.client(respond) as restarted:
            self.assertIn("Confirmed", restarted.get(BASE + "?user_id=alice").text)
            self.assertNotIn("Alice", restarted.get(BASE + "?user_id=bob").text)
            self.assertIsNotNone(restarted.get(BASE + "?user_id=bob").json()["clarification"])

    def test_approval_only_resumes_the_submitting_user(self):
        writes = []

        def publish() -> str:
            """Publish the document."""
            writes.append("published")
            return "Saved"

        def respond(messages, tools):
            names = {t["function"]["name"] for t in tools}
            if ASK_TOOL in names:
                if not any(m.get_content_blocks("hint") for m in messages):
                    return call_tools(tool_call(ASK_TOOL, to="Editor", brief="Publish"))
                return text_response("Done")
            if any(b.name == "publish" for m in messages for b in m.get_content_blocks("tool_result")):
                return call_tools(tool_call(REPORT_TOOL, content="Done"))
            return call_tools(tool_call("publish"))

        role = self.db.with_suffix(".md")
        role.write_text("---\ndescription: Editor\n---\nPublish", encoding="utf-8")
        member = MemberRegistration(AgentRole("editor", "Editor", role), lambda *_: [FunctionTool(publish)],
                                    approval_tools=frozenset({"publish"}))
        with self.client(respond, [member]) as client:
            root = client.post(BASE + "/messages?user_id=alice", json={"text": "Publish"}).json()["root_job_id"]
            pending = self.wait_for(client, "alice", lambda v: v["pending"])["pending"]
            job = client.get(f"{BASE}/jobs/{root}?user_id=alice").json()
            self.assertIn("demo::Editor", [child["actor_session_key"] for child in job["children"]])
            decision = {"reply_id": pending["reply_id"], "tool_call_id": pending["tool_call_id"], "approved": True}
            self.assertEqual(client.post(BASE + "/decision?user_id=bob", json=decision).status_code, 409)
            self.assertFalse(writes)
            self.assertEqual(client.post(BASE + "/decision?user_id=alice", json=decision).status_code, 202)
            self.wait_for(client, "alice", lambda v: not v["busy"])
            self.assertEqual(writes, ["published"])

    def test_invalid_or_conflicting_user_never_falls_back_to_default(self):
        with self.client(lambda *_: self.fail("No request should have been accepted")) as client:
            for user in ("", "   ", "alice::x", "a/b", "x" * 65):
                self.assertEqual(client.get(BASE, params={"user_id": user}).status_code, 422)
            self.assertEqual(client.get(BASE + "?user_id=a&user_id=b").status_code, 422)
            for suffix, value in (("?user_id=a", "b"), ("", None), ("", 3)):
                response = client.post(BASE + "/messages" + suffix, json={"user_id": value, "text": "No"})
                self.assertEqual(response.status_code, 422)
            self.assertEqual(client.get(BASE + "/jobs").json(), [])
